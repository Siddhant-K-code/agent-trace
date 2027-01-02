# Command reference

Full flag reference for every `agent-strace` command, in the order `agent-strace --help-all` lists them: the commands that
[review an agent pull request](#review-an-agent-pull-request), the [capture](#capture-sessions) and [session](#look-at-a-session) commands they need, then [plumbing](#plumbing) and [labs](#labs-commands) commands.

---

## Global options

```
agent-strace [--trace-dir DIR] <command> ...
agent-strace --help-all
```

| Flag | Default | Description |
|---|---|---|
| `--trace-dir DIR` | `$AGENT_TRACE_DIR`, else `.agent-traces` | Trace store that commands read and write |
| `-h`, `--help` | | List the commands for reviewing an agent pull request, and the capture and session commands they need |
| `--help-all` | | List every command, including plumbing and [labs](labs.md) commands |
| `--version` | | Print the version |

The store is chosen in this order:

1. `--trace-dir DIR`, when given.
2. `$AGENT_TRACE_DIR`, when set to a non-empty value. Hooks and auto-instrumentation write to the same directory, so `list`, `replay`, `health`, `mcp` and the other commands see their sessions.
3. `.agent-traces`.

An empty `AGENT_TRACE_DIR` is treated as unset. Relative paths resolve against the current working directory.

### Colour

On a terminal, `--help`, `labs`, the [`update`](#update) screens, the [new version notice](#new-version-notice), the text output of `setup`, `health`, `list`, `replay`, `stats` and `review`, and the events that `record --verbose` and `record-http --verbose` print use colour: status words such as pass, partial and fail, session IDs, event types and section headings. Output to a pipe or a file gets none of that colour. JSON, markdown, CSV, SARIF and every file a command writes never have colour.

| Variable | Effect |
|---|---|
| `NO_COLOR` | Any non-empty value turns that colour off |
| `TERM=dumb` | Turns it off |
| `FORCE_COLOR` | A non-empty value other than `0` or `false` turns it on, even in a pipe. `NO_COLOR` and `TERM=dumb` still win |

On Windows, agent-strace turns on virtual terminal processing for the console and prints no colour where it cannot. On Python 3.14, help uses these rules instead of Python's own help colour, so help looks the same on Python 3.10 to 3.14. In a pipe or a file, `list`, `replay`, the `stats` summary and the `--verbose` events print the same text as on a terminal, without the colour codes.

---

## Help and labs

### `labs`

```
agent-strace labs
```

Lists the labs commands by group, with one-line help, and exits 0. Labs commands are experimental or specialist commands outside the review job. They keep their names, flags, output and exit codes, and print no warning unless they are [deprecated](labs.md#deprecated-commands); only `agent-strace --help` leaves them out. `labs` marks a deprecated command `(deprecated)`. See [labs.md](labs.md).

`agent-strace --help` also leaves out plumbing that other tools call: `hook`, `pr-comment`, `export`, `inspect`, `tree`, `annotate`, `validate` and `backfill-meta`. `agent-strace --help-all` lists every command.

---

## Session IDs

A command that takes a session ID also takes a prefix of one.

- An exact ID wins, even when a longer ID starts with it. `run1` selects `run1`, not `run10`.
- If `run1` is in the trace directory but is not a session, for example after its `meta.json` is moved out, `run1` finds no session. It does not select `run10`. `verify` reads only `events.ndjson`, so it still checks `run1` when `run1/meta.json` is a regular file it cannot read.
- A prefix that matches one session selects that session.
- A prefix that matches two or more sessions is refused. Nothing is read or written, and the command exits 1 with one line:

```
Error: session ID prefix aaaa matches 2 sessions: aaaa111100000001, aaaa222200000002
```

The line names at most 5 IDs in sorted order, then `and N more`. Give a longer prefix or the full ID. `agent-strace list` shows the IDs. A session with a corrupt `meta.json` counts as a match. `cost --tenant` counts only that tenant's sessions. `review`, `pr-comment`, `setup --verify --live`, the server and MCP tools report the refusal their own way. See [`list`](#list).

An argument that is not a valid session ID, such as `..` or a path like `.agent-traces/abc123/`, is refused too. That is an argument that is empty, `.` or `..`, or holds `/`, `\` or a control character. Nothing is read or written, and the command exits 1 with one line. The line shows the argument as a Python string literal, so a control character prints as its escape:

```
Error: invalid session ID or prefix: '..'
```

This holds for a session ID given as an argument or with `--session`, `--diff` or `--parent`, and for the second ID of `diff`, `compare` and `eval compare`. `health` prints the same line. `review`, `pr-comment` and `setup --verify --live` print it in their own line, as in `review: invalid session ID or prefix: '..'`. `review` exits 2. An empty argument keeps its meaning in a command that gives it one, such as the latest session.

A session whose directory or `meta.json` is a symlink is not read, and the link is not followed. Neither is a session whose `meta.json` is not a regular file. Such a session counts as not found. `list` does not show it, and a command given its ID prints `Session not found: ID` and exits 1. The hooks and the collector still refuse to write to it.

---

<a id="replay-and-inspection"></a>

## Recorded text in output

Traces keep the raw text, which can hold escape codes and line breaks.
`replay`, `record -v`, `record-http -v`, `explain`, `blame`, `tree`, `approval list`,
`dashboard`, `review`, `pr-comment`, `standup`, `oncall`, `cognitive-debt`,
`cost`, `fingerprint`, `drift`, `skills`, `token-budget`, `budget-report`,
`team-report`, `regression`, `annotate --list`, `optimize`, `audit`,
`audit-readiness`, `verify`, `policy generate`, `policy backtest`,
`policy diff`, `policy coverage`, `mcp-scan`, `a2a-tree`, `why`, `timeline`,
`diff`, `compare`, `postmortem`, `stats`, `list`, `mcp feedback`, `import --discover` and the record types in the `import` summary show each character that
Python's `str.isprintable()` rejects as its escape, such as `\x1b`, `\n` or
`\u202e`, so recorded text cannot move the cursor, hide a command or write to
the clipboard. `pr-comment` posts
the same escapes, so a bidi control cannot make one path look like another on
the pull request. In the Markdown from `review --format markdown` and
`pr-comment`, CR and LF show as spaces. In prompts, responses, tool output,
error messages, reasons, annotation notes, cluster descriptions, `standup`
uncertainty lines, phase names, hint phrases, test results, A2A tasks, the
`mcp feedback` text, intent and arguments, and the
`postmortem` root cause and recommendations, each run of whitespace shows as
one space instead. The `optimize` preview splits the proposed addition at LF
only, as `--apply` writes it, and shows each line on its own `+` line, so a CR
or U+2028 shows as an escape. The prompt that `compare --rerun` prints keeps
its lines and indentation, and shows each backslash as `\\`, so its escapes
read back to the exact prompt. The agent-stated purpose and goal lines in
`replay`, `explain` and `review`, and the agent-stated intent lines in
`explain`, are stricter: text that is not
[short plain text](review.md#the-agents-stated-goal) is left out, not escaped.
`inspect`, `approval show`,
`review --format json`, `cognitive-debt --format json`,
`regression --format json`, `annotate --list --export-format json`,
`timeline --format json`, `compare --format json` and
`mcp feedback --format json` print JSON with the raw
text. Every JSON and CSV output keeps the raw text, and so do the fingerprint
files that `fingerprint --output` and `drift --save-baseline` write, and the
`postmortem.md` file that `postmortem` writes. `export --format csv`,
`cost --breakdown provider --csv` and `team-report --export csv` change only a
lone UTF-16 surrogate, such as `\ud83d`. UTF-8 cannot encode one, so they
write its escape, the same text the trace file holds.

On Windows, Python often uses cp1252 when you pipe output or redirect it with
`>`. If standard output uses a strict encoding other than UTF-8, the CLI writes
each character it cannot encode as a `\uXXXX` escape. Characters above U+FFFF
use two escapes (a surrogate pair), so JSON still parses. A text report also
prints recorded backslashes literally, so `\u2500` could be an escaped character
or the original text. Set `PYTHONIOENCODING=utf-8` to write UTF-8 instead.

---

## Review an agent pull request

### `review`
```
agent-strace review [SESSION_ID ...] [--format text|json|markdown]
                    [--branch NAME] [--fail-on STATUSES]
                    [--min-confidence low|medium|high]
                    [--findings NAMES] [--config FILE]
                    [--evidence-packet FILE] [--cognitive-debt FILE]
                    [--cognitive-debt-mode report|check]
                    [--artifact-url URL]
                    [--commits RANGE] [--otel-logs FILE]
                    [--agent-trace-records FILE]
                    [--publish-note | --from-note] [--entire]
                    [--strict-links] [--ci-checks] [--coverage FILE]
                    [--disclosure off|report|check] [--pr-body FILE]
                    [--junit FILE] [--change-record FILE] [--approvals]
                    [--pr-artifact]
```
A separate, read-only mode [investigates one GitHub PR](review.md#investigate-a-github-pr).

```
agent-strace review --pr URL [--pr-store DIR ...] [--pr-metadata FILE] [--format text|json]
```

| Option | Behavior |
|---|---|
| `--pr` | GitHub.com pull request URL or `OWNER/REPO#NUMBER`. Search tool calls, independently of the checkout, branch and changed files. |
| `--pr-store DIR` | Repeat once per local store. The supplied list replaces the default store. Without it, use the global `--trace-dir`, `AGENT_TRACE_DIR` or the current directory's `.agent-traces`, in that order. The configured workspace still applies. |
| `--pr-metadata FILE` | Read up to 64 KiB of GitHub CLI JSON from a file or `-` for stdin. Supply `url` and `headRefOid`. Include `mergedAt` and `mergeCommit` to compare times and merge IDs. A different PR or malformed metadata fails the lookup. |
| `--format` | `text` (default) or `json`. Store numbers follow the selection order. Summaries omit commands, prompts, paths and response bodies. Treat the returned identifiers as internal. |

This mode makes no network requests, sends no telemetry and writes no trace
files. Run it separately from grading, approval checks and publication. Exit
0 means the selected stores were read, even for zero matches. Exit 1 means
incomplete coverage. Check each store's `status`, `read` and `skipped` counts.
Exit 2 signals invalid arguments or metadata.

Report what the linked sessions can show a PR reviewer: rationale, scope,
validation, stewardship, and evidence health. Each finding has a status
(`present`, `partial`, `missing`, `inconclusive`), a confidence (`high`,
`medium`, `low`), and its evidence source. Prompt text and command strings are
never printed. Text output shows the goal the agent stated for a session when
it is short plain text; see
[the agent's stated goal](review.md#the-agents-stated-goal). See
[review.md](review.md).

The findings also list what the sessions did that a reviewer may want to
look at: [approvals and merges the session submitted](review.md#approvals-and-merges-the-session-submitted),
[scripts it wrote and ran](review.md#scripts-the-session-wrote-and-ran),
[files changed with no recorded write](review.md#files-changed-with-no-recorded-write),
[packages it installed](review.md#packages-the-session-installed),
[dependency changes](review.md#dependency-changes),
[network activity](review.md#network-activity),
[destructive commands](review.md#destructive-commands),
[changes to the files that control capture](review.md#changes-to-the-files-that-control-capture),
a passing retry that [ran fewer tests](review.md#a-passing-retry-ran-fewer-tests)
or [changed the failing assertion](review.md#a-passing-retry-changed-the-failing-assertion),
[added suppressions and test skips](review.md#added-suppressions-and-test-skips),
[numeric and time-zone changes](review.md#numeric-and-time-zone-changes),
[which code the tests ran on](review.md#check-which-code-the-tests-ran-on),
and which [named tests](review.md#findings) were fixed, stayed green or broke.
Most of them never change a status. Each section says when one does.

| Flag | Description |
|---|---|
| `SESSION_ID ...` | Session IDs or prefixes; otherwise use sessions attributed to the current branch |
| `--format text\|json\|markdown` | Terminal text, versioned JSON, or a PR comment body (default: `text`) |
| `--branch NAME` | Branch to link sessions by (default: from CI or git) |
| `--fail-on STATUSES` | Comma-separated statuses that fail: `missing`, `partial`, `inconclusive`, or `none` (default: `missing`) |
| `--min-confidence low\|medium\|high` | Lowest confidence that can fail the check (default: `medium`) |
| `--findings NAMES` | Comma-separated findings the threshold applies to: `rationale`, `scope`, `validation`, `stewardship`, `evidence` (default: all) |
| `--config FILE` | Config file with a `review` block (default: `.agent-strace.yaml`, `.yml`, or `.json` if present) |
| `--evidence-packet FILE` | Evidence packet HTML from `share`. Shown as uploaded, local and not uploaded, or not generated. |
| `--cognitive-debt FILE` | JSON from `cognitive-debt --format json`. Reads `schema_version` 1 and `status`. `unknown` is unavailable, never a pass. |
| `--cognitive-debt-mode report\|check` | `report` adds the result. `check` also fails unless the result is a pass (default: `report`). |
| `--artifact-url URL` | https URL of the uploaded artifact. Without it, files are shown as not uploaded. |
| `--commits RANGE` | Git revision range to read `Entire-Checkpoint`, `Agent-Logs-Url`, `Claude-Session`, `Amp-Thread-ID`, `Assisted-by`, `Generated-by` and `Made-with` trailers, agent co-authors, Copilot cloud agent authors, Google Jules authors and committers, and aider name suffixes from |
| `--otel-logs FILE` | Claude Code OpenTelemetry logs export, OTLP JSON or JSON Lines, to read `safety_event` from |
| `--agent-trace-records FILE` | [Agent Trace](git-ai-and-agent-trace.md) records to read line attribution from: one JSON record, a JSON array, or JSON Lines |
| `--publish-note` | Write the findings to a git note on HEAD in `refs/notes/agent-strace`. Needs a session named on the command line or matched by branch. A branch match whose sessions wrote none of the pull request's files (`branch_unverified`) is refused: name the session. See [review notes](review.md#review-notes). |
| `--from-note` | When no session is linked, read the findings from the review note for the head commit |
| `--disclosure off\|report\|check` | Compare the AI assistance the PR declares with the agent evidence. `report` adds the result, `check` also fails on `evidence_not_declared` or `agent_signoff` (default: the config file, then `off`) |
| `--pr-body FILE` | PR description to match disclosure patterns in (default: the GitHub `pull_request` event, then GitLab's `CI_MERGE_REQUEST_DESCRIPTION`). Needs the check on with `pr_body` as a source. |
| `--entire` | When no session is linked by name, by branch or by the pull request's changed files, review the Entire checkpoints that `Entire-Checkpoint` trailers in `--commits` name, read from this clone with git. With `--from-note`, the review note is read when no checkpoint session is. Needs `--commits`; cannot be combined with `--publish-note`. See [Entire checkpoints](#entire-checkpoints-in-review). |
| `--strict-links` | Review only agent-trace sessions named on the command line, matched by branch, or that wrote the pull request's files in this repository (`file_overlap`). A session linked by `commit_time`, `latest`, `file_overlap_other_branch`, `file_overlap_unverified` or `branch_unverified` (on the PR branch, but wrote none of its files) is refused: listed as refused, not reviewed, and with `--entire` or `--from-note` the Entire checkpoints or the review note are read in its place. Review notes are not session links, so a note found by a weak note link is still read, with `low` evidence confidence. With no session left every finding is `inconclusive`, which the default threshold passes. `--fail-on` replaces the default threshold, so fail such a pull request with a second, Evidence-only run: `--fail-on inconclusive --min-confidence low --findings evidence`. See [strict links](review.md#strict-links). |
| `--ci-checks` | Also read the GitHub check runs and commit statuses on the head commit (the pull request's head in a pull request job, else the end of `--commits`, else `HEAD`) and check the session's test runs and "tests passed" claims against them. A red CI after the session's tests passed, after a review note reported a `present` validation, or after the agent said they passed, makes a `present` validation finding `partial`. Needs `GITHUB_TOKEN` or `GH_TOKEN` and `GITHUB_REPOSITORY` or a GitHub `origin` remote. When CI cannot be read, stderr says why, the finding records `unreadable`, and the result is unchanged. Without the flag no CI is read. Cannot be combined with `--publish-note`. See [check test claims against CI](review.md#check-test-claims-against-ci). |
| `--coverage FILE` | Coverage report from the test run: coverage.py JSON, Istanbul `coverage-final.json`, LCOV, Cobertura XML or a Go cover profile, read from the file. Lists the pull request's changed source files (else the files the linked sessions wrote) that the report shows with zero executed lines, in `facts.coverage` of the validation finding. A zero-coverage file makes a `present` validation `partial`. A file the report does not name, or that a report path could name but does not say which, is unknown. A report older than a change to a changed file is `stale` and not compared. A missing or unreadable report prints one warning on stderr and leaves the result unchanged. Cannot be combined with `--publish-note`. See [find changed files no test ran](review.md#find-changed-files-no-test-ran). |
| `--junit FILE` | Also write the review as JUnit XML, for the test report and merge check of GitLab, Azure Pipelines, Bitbucket Pipelines, Jenkins or any CI that reads JUnit. See [gate merges on any forge](review.md#gate-merges-on-any-forge). |
| `--change-record FILE` | Also write a JSON change record of the pull or merge request, for change-management evidence. See [change record](review.md#change-record). |
| `--approvals` | With `--change-record`, read the GitHub pull request's reviews and commits into the record's `approval` block, with whether an approval of the change's head SHA is independent of the author, the commit authors, the session operators and the tool calls of linked sessions. A bot's approval is listed but never independent. On a bot-opened pull request, an assignee's or co-author's approval is not independent either, and `independent` is `unknown` when nothing names who asked for the change; see [bot-opened pull requests](review.md#bot-opened-pull-requests). Reads `GITHUB_TOKEN` or `GH_TOKEN`. Never changes the gate. See [approvals](review.md#approvals). |
| `--pr-artifact` | Also publish the review to the GitHub pull request's Artifacts tab (public preview), tied to the reviewed commit: the pull request's head in a pull request job, else `HEAD`. The Markdown artifact `agent-trace review` has a header that names the commit, a table of the recorded checks with their last result and the files changed after each, and the review Markdown. The HTML artifact `agent-trace evidence packet` is the privacy-minimized evidence packet of the first linked session in the trace store, rendered again as `share SESSION` writes it, so a full-content packet is never published; the review links it. Reads `GITHUB_TOKEN` or `GH_TOKEN`, the repository from `GITHUB_REPOSITORY` or the `origin` remote, and the pull request from the CI event or the current branch. Reads the pull request first and publishes neither when its head is not the reviewed commit. Refused in a merge queue run. Prints one line on stderr for each artifact: published, with its URL when known; not published, because the head moved on; or could not be published, and why. Never changes the exit code. See [Artifacts tab](review.md#artifacts-tab). |

`--publish-note` prints the push command to stderr. The note holds the
findings, the session IDs and links, and each session's event count, event
SHA-256 and hash-chain state, but no prompt or tool content. A weak link, more
than 50 sessions or 500 `--commits` commits, or a note over 64 KiB exits `2`
and writes nothing. Otherwise the exit code follows the threshold.

`--from-note` looks for the PR head commit (from the pull request event, or
HEAD), then the `--commits` commits newest first. A note attached to a commit
comes first, then a note published for a commit with the same patch ID. A
note found any way but on the head commit is a weak link. A note that is over
64 KiB, is not valid JSON, nests too deep, or has a field of the wrong type is
`unsupported` and not used. The report says the findings were reported by the
author's machine and are unsigned, and JSON adds a top-level `note`:

| Key | Value |
|---|---|
| `ref` | `refs/notes/agent-strace` |
| `state` | `used`, `not_found`, `unsupported`, or `skipped` (sessions were found) |
| `reason` | Why no note was used, or `null` |
| `head` | The commit looked up |
| `commit` | The commit whose note was used or refused |
| `ci_commits` | Commits checked |
| `match` | Only when used: `head`, `rewritten`, `commit`, or `patch_id` |
| `link` | Only when used: `note`, `note_rewritten`, `note_commit`, or `note_patch_id` |
| `weak` | Only when used: `true` unless `match` is `head` |
| `newer_commits` | Only when used: commits newer than `commit` on the branch |
| `covered_commits` | Only when used: commits checked that the note names |
| `reported_by`, `signed` | Only when used: always `author` and `false` |
| `published_at`, `tool`, `note_head`, `head_patch_id`, `branch`, `sessions` | Only when used: from the note |

#### Entire checkpoints in review

`--entire` reads each checkpoint that an `Entire-Checkpoint` trailer in the
`--commits` range names, from refs under `refs/entire/checkpoints/` or the
`entire/checkpoints/v1` branch, and reviews its sessions instead of the
agent-trace sessions. Nothing is fetched or written to the repository, and the
trace store is opened read-only: the sessions live in a temporary store for the
run. Each
session is linked as `entire_checkpoint`, a strong link. The Evidence health
finding grades it `partial`, never `present`, with the reason
`provider_blind_spot`: a checkpoint is the session author's own record, read
after the session from Entire's compact transcript. See
[Entire checkpoints](evidence-health.md#entire-checkpoints) for what is read
and how a session is graded.

The review also checks the signature on each checkpoint's commit and reports
one state per checkpoint: under `checkpoint_signatures` in JSON, and in a
"Checkpoint signatures" section in text and Markdown. A `bad_signature` adds a
warning line. The state is reported and never graded: it does not change a
finding, the threshold or the exit code. See
[Checkpoint signatures](review.md#checkpoint-signatures).

A session named on the command line, matched by branch, or that wrote the
pull request's changed files (`file_overlap`) takes precedence:
the checkpoints are not read, and stderr says so. When no Entire session is
read, stderr names any checkpoint not in the clone with the fetch command, and
the review falls back to the review note with `--from-note`, else to agent-trace
sessions. `pr-comment --review --entire` builds its findings the same way, and
also opens the trace store read-only. When it reads the checkpoints, it
neither reads nor summarizes the weakly linked agent-trace sessions. In
the GitHub Action, `review-fetch-agent-refs` fetches the checkpoints a pull
request names; see [evidence order](review.md#evidence-order). A checkpoint
that cannot be read, such as one whose `metadata.json` is not a JSON object,
that holds a file over 64 MiB or more than 64 session directories, is skipped
and named on stderr with the reason; the other checkpoints are still read. So
is a session within a checkpoint that cannot be turned into an agent-trace
session. A field of the wrong type, such as a `files_touched` that is not a
list, reads as absent. One review reads at most 512 MiB from checkpoints in
total; checkpoints past that are skipped the same way. An invalid or
unreadable `--commits` range exits `2`, even when a linked session means the
checkpoints are not read. So does a range of more than 500 commits, since
checkpoints are read from at most 500; narrow `--commits`.

`--commits` and `--otel-logs` add [external evidence](evidence-health.md#external-evidence)
signals to the evidence health finding: in text and markdown after the
findings, and in JSON as `facts.external` on the `evidence` finding and as
top-level `external`, in the same shape as `health --format json`. They never change a finding's status,
the threshold or the exit code. Only `--disclosure check` can fail on them.

`--commits` also reads [git-ai notes](git-ai-and-agent-trace.md) when the clone
has `refs/notes/ai`, and `--agent-trace-records` adds one more signal. The
Scope finding then lists the files with agent lines that no linked session
wrote, in text as "Agent lines from external attribution, not written in a
linked session (not graded)" and in JSON as `facts.external_attribution`.

`--disclosure` adds the [disclosure check](review.md#disclosure): what the PR
description and the commit messages in `--commits` declare, compared with the
linked sessions and the external evidence. With `--from-note`, the sessions in
the review note on the head commit count as linked. The check's state is one of `consistent`,
`declared_no_evidence`, `evidence_not_declared`, `agent_signoff` and
`not_compared`, in text and markdown after the external evidence and in JSON
as top-level `disclosure`. The PR description is never printed. The config
keys are `disclosure`, `disclosure_patterns` and `disclosure_sources`.

A `--commits A..B` range also gives the files the PR changes
(`git diff A...B`). In a pull request job without it, they come from the
target branch the CI system names: `GITHUB_BASE_REF` on GitHub, or the GitLab,
Bitbucket, Azure Pipelines or Gerrit variable listed in
[how sessions are linked](review.md#how-sessions-are-linked). A session found
by branch or only by commit time must have written one of them while the PR
was made: from 24 hours before its first commit to an hour after its last.
A write counts in this checkout, a worktree `git worktree list` shows, or a
worktree or clone of this repository that the session's git commands made,
and not on another branch those commands name. A branch link stands when one
of its sessions wrote a changed file. Otherwise the session that wrote the
most is linked by `file_overlap` when it wrote them on the PR branch or was
recorded in this repository, and by the weak `file_overlap_unverified` when
its repository is not known; only a `file_overlap` session replaces a branch
link. Sessions recorded in another repository are
skipped. With no overlap, a session on the PR branch is linked by the weak
`branch_unverified`; otherwise the report has no session, unless the
time-linked session's capture shows no file writes and it has an event in
the PR's window. Scope lists the
changed files no linked session wrote as `facts.pr_files_not_written` (at most
50, with `facts.pr_files_not_written_count`). JSON
has a top-level `evidence`: `linked`, `weak` (a weak session link caps every
confidence at `low`), or `none`. See [the PR's changed files](review.md#the-prs-changed-files).

`--junit` writes one test case per finding, plus one for the cognitive debt
check and one for the disclosure check when they are on. A finding that fails
the threshold is a failure, and an inconclusive finding that does not is
skipped, so the file has a failure exactly when the review exits `1`. Suite
properties give the result, the evidence state, the branch, the threshold and
the linked sessions. The file holds no prompt text, command strings or
timestamps. It is written before the review prints, and only when the review
exits `0` or `1`: when the review exits `2`, an existing file is left as it was.

`--change-record` writes one `agent-strace-change-record/v1` JSON record: the
pull or merge request and pipeline, read from the CI environment; each linked
session with its link, evidence source and `source_trace_sha256`, the digest
its evidence packet records; the five findings as request, scope, testing,
human oversight and evidence health; the gate result; the keys to join the
forge's approval on; and what the record does not show. It holds no prompt
text, command strings or generation time. It is written like `--junit`, and
with both flags both files are written or neither is: a path that is not a
regular file, such as a directory, is refused before either is written. The two
flags cannot name the same file, which on a file system that ignores case
includes names that differ only in case. A merge queue run records no head
SHA, and its source branch is the pull request's head branch that the review
read. A pull request job whose event payload cannot be read records no head
SHA either, and the record's limits say so. A GitLab merge request from a fork
is named in the target project.
Sessions that `--strict-links` refused are listed as refused.
The branches and head SHA are read as the review reads them to link sessions,
and the repository is named as its host names it (on Azure Repos, with its
organization and project).
An Entire session's digest is the same on every run, and equals that of the
session `import --entire --commits` stores from the same range in the same
workspace.
`--approvals` adds the
approvals GitHub has when the record is written, compared with the change's head
SHA (in a merge queue, the pull request's head on GitHub); when they cannot be
read, the record says why, one warning line without the token goes to stderr,
and the exit code is unchanged.

Flags override the config file. Exit codes: `0` pass, `1` threshold,
cognitive debt or disclosure check failed, `2` bad config, unknown session,
an invalid `--fail-on`, `--findings` or `--artifact-url` value,
unreadable `--pr-body`, a `--commits` value that is not a revision range,
`--entire` without `--commits`, `--publish-note` with `--from-note`,
`--entire`, `--ci-checks` or `--coverage`, `--approvals` without
`--change-record`, `--junit` and `--change-record` naming the same file, a
note that could not be published, or a `--junit` or `--change-record` file that
could not be written. A missing `--evidence-packet`, `--cognitive-debt`,
`--coverage`, `--otel-logs` or `--agent-trace-records` file is reported as
unavailable and does not exit `2`.

### `share`
```
agent-strace share [session-id] [-o FILE | --stdout] [--open]
agent-strace share [session-id] --include-content [--postmortem] [-o FILE | --stdout] [--open]
agent-strace share [session-id] [--include-content] --dry-run [--format text|json]
agent-strace share --assignment [session-id] --output submission.zip
```
Generate a self-contained HTML evidence packet. No server is needed. The default
packet is privacy-minimized. It preserves event order and timing, tool names and
effect categories, provider and capture provenance, evidence health and known
gaps, failures, retries, recovery, redaction state, and annotations explicitly
marked shareable. It omits prompts, responses, commands, paths, tool input and
result values, and other content-rich values.

Values from the trace are escaped in the HTML, so markup in them shows as text.

The packet opens with a cover: the agent, a one-line summary, and the
session's shape, one bar per step with taller bars for slower steps and red
for failures. Its status pills open on hover or click: a failure pill says
what failed and why, and the recording pill (`Recording has gaps` for
evidence health `partial`) lists what the recording may miss. Below it come the turns at a glance (one row per prompt and the
work after it), what to check (evidence health, failures and recovery, where
the time went, tools used), and a trace explorer. The explorer lists every
step by turn, pairs each tool call with its result, and shows the selected
step's input, output and attributes. Press `/` to search it and the arrow keys
to move between steps. The page uses the reader's system font and makes no
network request. The packet's own record (session, mode, evidence source,
times, counts, status) and its disclosure manifest close the page.

The packet and HTML replay label a tool step `Succeeded` only for exit code
zero or an explicit `success: true` or `ok: true` without a conflicting
signal. For shell tools, they also read a top-level `exit_code` from a
serialized result or an exit line in a shell header or footer. A bare
zero inside command output cannot establish a pass. Copilot's final
shell footer also supplies the numeric exit code for the review table.
Duplicate keys or conflicting status fields in that object leave the
outcome unknown.
An assertion mentioning an expected exit code is ordinary output.
OpenCode can record output without the command's exit status, and Codex
can report a failing command as a normal tool result. See the
[capture matrix](capture-matrix.md) for provider gaps.

A result without a reliable status has outcome `unknown` and shows
`Exit status not recorded`. A call with no result shows `No result recorded`.
The cover counts both and uses a neutral `No failures recorded` label when
no failure is known. A conflicting error event still counts as a recorded
error, but leaves the tool outcome unknown. Retrying the same operation
counts as a retry even when its outcome is unknown. Only an explicit
success resolves a failure.

The minimized packet keeps only boolean success flags and numeric exit
codes from these fields. It drops free text even in a field named `success`.
Packet-local IDs preserve each call's link to its result. Conflicting tool
IDs leave the result unpaired, and an unpaired failure stays visible even
when another step recovered. The [review check](review.md#findings) can
separately assess an individual test runner from its summary.

Recognized shell calls in a minimized packet include a `checks` list. Each
entry gives the fixed runner label and kind used by `review`, its outcome,
and, when relevant, whether a runner summary supplied the result or an exit
status was missing. Search for a runner such as `unittest` to find every run,
or use the step number from [Recorded checks](review.md#artifacts-tab).
The shell and runner outcomes can differ. For example, a pipeline may exit
successfully while the runner reports a failure.

The packet's `Est. cost` and its estimated cost breakdown appear only when the
trace records a model name or token usage. Otherwise `Est. cost` says `not
captured` and no breakdown is shown.

The packet names where its evidence came from: `agent-trace session` for a
session recorded by hooks or added with `import`, and `Entire checkpoint` for
one added with [`import --entire`](#entire-checkpoints). An Entire packet also
names the checkpoint IDs and, after `import --entire --commits`, the commits
whose trailers name them. A file write made from the checkpoint's
`files_touched` list says it is listed there, not an observed write. A value
the checkpoint does not record, such as the start time, the duration, or the
tool calls of a session without a compact transcript, shows `not recorded`
instead of a time or a zero.

| Flag | Description |
|---|---|
| `session-id` | Session ID or prefix (default: latest session) |
| `-o`, `--output FILE` | Output path (default: `session-<first 12 characters of the ID>.html`) |
| `--stdout` | Write the HTML to stdout instead of a file |
| `--open` | Open the written HTML in the default browser |
| `--include-content` | Include full prompts, responses, commands, paths, tool inputs, tool results, and other content-rich values |
| `--postmortem` | Include postmortem analysis; requires `--include-content` |
| `--dry-run` | Print a value-free disclosure preview instead of writing HTML |
| `--format text\|json` | Preview format (default: `text`); requires `--dry-run` |
| `--assignment` | Write a privacy-minimized assignment ZIP instead of HTML |

Use `--include-content` only when a full replay is required. This is the
migration path for users who previously relied on ordinary `share` output
containing full event payloads and every annotation. The generated file displays
a full-content warning. `--postmortem` now returns an actionable error unless
`--include-content` is also present.

Every packet embeds a versioned disclosure manifest with the packet schema,
agent-strace version, selected mode, evidence-health result, provider and
capture provenance, redaction and anonymization state, limitations, behavior
counts, and deterministic SHA-256 integrity references. Its provenance holds
`evidence_source` and, for an Entire checkpoint, `entire_checkpoint` with the
checkpoint IDs, the commits, and `not_recorded`, the values the checkpoint
does not record; otherwise `entire_checkpoint` is null. Source traces and
annotation sidecars are read-only inputs and are not changed.

`--dry-run` matches the selected output mode. Without `--include-content`, it
reports `minimized`. With `--include-content`, it reports `include_content`.
The preview includes category counts, included and omitted annotation counts,
redaction and anonymization actions, sensitive-field warnings, evidence-health
status, known-gap count, provider and capture provenance, included categories,
omitted categories, and limitations. It never prints prompt, response, command,
path, result, or annotation text. No HTML is written, printed, or opened.
`--output`, `--stdout`, and `--open` are ignored with a note on stderr, so the
flag can be appended to the command being reviewed. `--format json` prints one
object with `session_id` plus the
[disclosure preview](share-disclosure-preview.md) fields.

`--assignment` instead creates a deterministic, privacy-minimized ZIP with a
sanitized trace, offline replay, derived stats/cost/lint reports, and a versioned
manifest. It cannot be combined with `--stdout`, `--open`, `--postmortem`, or
`--dry-run`. It also cannot be combined with `--include-content`. Assignment
bundles keep their separate privacy format and are not evidence packets. The
output name must have a lowercase `.zip` suffix and is atomically written with
owner-only permissions. On Windows the file instead gets the access rules of
its folder. The trace store and the output path may pass through
root-owned operating system links such as `/tmp` on macOS. Other symlinks in
their parent directories are refused; see
[Symlinked parent directories](#symlinked-parent-directories). See the
[assignment review guide](hiring.md) for the privacy boundary and
interpretation limits.

Every event's `data` must be a JSON object. If any event's `data` is an array,
string, number, boolean, or null (for example after a hand edit or from another
writer), share exits 1 before it writes, prints, or opens anything. This applies
to ordinary share, `--dry-run`, and `--assignment`, so the preview never succeeds
for a session that share refuses. Ordinary share and `--dry-run` name the first
such event by position and event type and count the rest, for example
`Error: session event data must be an object: event 4 of 9 (tool_result) has
string data; 1 more event has non-object data`. The message never includes data
values. The preview refuses these sessions instead of counting them, because key
names cannot be read from a non-object payload. Other commands that read event
data refuse the same way; see
[Sessions with non-object event data](#sessions-with-non-object-event-data).

Ordinary share and `--dry-run` also exit 1 this way when the session's
`started_at`, or its `ended_at` when it is not `null`, is not a Unix time in
seconds. The line is `Error: session started_at must be a Unix time in seconds`,
or the same for `ended_at`.

### `cognitive-debt`
```
agent-strace cognitive-debt [--session ID] [--since DATE] [--until DATE]
                            [--by repository|branch] [--threshold N]
                            [--format text|json|badge] [--output FILE]
                            [--json-output FILE] [--badge-output FILE]
                            [--github-token TOKEN]
                            [--commits RANGE] [--agent-trace-records FILE]
                            [--outcome-days N]
```
Measure review coverage for agent-written code from trace write events and git history. The metric is reported at repository and workflow scope. It does not measure code quality, claim causation, or rank individuals. The report works without a GitHub token. When git history is unavailable, affected review state is unknown rather than zero review. See the [cognitive debt badge guide](cognitive-debt.md) for the versioned JSON contract, Shields output, CI upload, and release examples.

Each write counts the lines it adds, read from the argument shapes of Claude Code, Codex, GitHub Copilot CLI, Cursor and Gemini CLI. Failed and dry-run calls are not counted, nor are files in no git repository, such as an agent's plan file. Local review evidence is read from the session's branch only, and only a `Reviewed-by:` trailer naming another person counts (weight 0.75). With `--github-token`, reviews and comments by people other than the pull request author count; a merged pull request alone does not. When the recorded `working_dir` is missing, git runs in the current checkout if one of its remotes names the session's `git_repo` and the recorded directory was the repository root. See [Agent-written lines](cognitive-debt-review-coverage.md#agent-written-lines) and [Review evidence](cognitive-debt-review-coverage.md#review-evidence) for every rule and weight.

| Flag | Description |
|---|---|
| `--session ID` | Score one session by ID or prefix |
| `--since DATE` | Start of reporting window. Accepts ISO dates or durations like `30d`; default is `30d` |
| `--until DATE` | End of reporting window. Accepts ISO dates or durations like `7d`; default is now |
| `--by repository\|branch` | Group summary rows by repository or branch. The legacy `author` value is accepted as an alias for repository and never emits individual rankings |
| `--threshold N` | Label known unreviewed coverage above this ratio; default is `0.7` |
| `--format text\|json\|badge` | Terminal text (default), versioned machine JSON, or Shields static JSON |
| `--output FILE`, `-o FILE` | Atomically write the complete output to a file |
| `--json-output FILE` | Also write the JSON report to this file, from the same run as the main output |
| `--badge-output FILE` | Also write the badge JSON to this file, from the same run as the main output |
| `--github-token TOKEN` | Optional GitHub token for merged PR review and comment evidence; local git works without it. Defaults to `AGENT_STRACE_GITHUB_TOKEN`, which keeps the token off the command line. |
| `--commits RANGE` | Also count agent lines from the [git-ai notes](git-ai-and-agent-trace.md) (`refs/notes/ai`) on the commits in this range |
| `--agent-trace-records FILE` | Also count agent lines from [Agent Trace](git-ai-and-agent-trace.md) records |
| `--outcome-days N` | Also follow each session's lines for N days after merge, at most `3650`; default is `0`, which leaves the outcomes out |

`--since` and `--until` take a duration as `Nd`, `Nh`, `Nm` or `Ns`, such as `7d` or `24h`, or an ISO date or time. A date, or a time with no zone, is UTC, and the report shows its dates in UTC.

With `--outcome-days N`, the report also says what happened to each session's lines after they were merged: `reverted`, `fixed`, `rewritten` or `untouched`. A session whose days have not passed is `too_recent`, never `untouched`. It reads local git history; with `--github-token` it also reads the titles and descriptions of the pull requests that matter. Without the flag, the JSON report's `outcomes` is `null`. See [Outcomes after merge](cognitive-debt.md#outcomes-after-merge).

`--json-output` and `--badge-output` let one run write every format, so the reports agree and GitHub is asked once. They are written before the main output; if any file cannot be written, `cognitive-debt` exits 1 with "report output could not be written safely". In one run, each GitHub API request is made at most once and shared by every file that needs it. When a request fails, those files count no GitHub review, and one warning on stderr gives the number of failed requests.

`--commits` and `--agent-trace-records` add one workflow per source, `git-ai notes` or `Agent Trace`, and an "External attribution" block that shows AI and mixed lines on separate lines. Both count as agent-written. Lines a reported session already captured count once, under that session. The reporting window does not apply to them. A source that cannot be read, or whose every note or record is malformed, exits 1 with `Error:`; a clone without `refs/notes/ai` also prints the command that fetches it. See [git-ai notes and Agent Trace records](git-ai-and-agent-trace.md#cognitive-debt).

`agent-strace watch --rules cognitive-debt:0.8` enables a live rule that alerts when a session has modified files that have not yet had human review.

The text report prints each file path relative to the session's recorded `working_dir` when the file is below it, and unchanged otherwise. JSON keeps the recorded `path` and adds `relative_path`, which is `null` when the file is not below the recorded `working_dir`. See [File paths](cognitive-debt.md#file-paths).

`cognitive-debt` exits 0 whatever status it reports, also `above_threshold`. To fail a pull request on it, pass its JSON to [`review --cognitive-debt FILE --cognitive-debt-mode check`](#review).

`cognitive-debt` exits 1 with "trace input could not be read safely" when a session it reads has a [corrupt](#list) `meta.json`. It exits 1 with the same line when the start time of a session it reads is not usable, with or without `--session`. Without `--session`, it reads every session in the store. With `--session`, it prints `Session not found: ID` and exits 1 when no session has that ID or prefix, or when the store refuses to read the session. See [Session IDs](#session-ids).

---

## GitHub Actions

The `agent-trace review` composite action runs the [reviewability check](review.md) on a pull request, writes the table to the GitHub Actions step summary, posts or updates one PR comment, and fails the step per the threshold, so it works as a required status check. When the eval config exists, it also runs evals, adds a scored table to the step summary, and exits non-zero on regression.

```yaml
permissions:
  contents: read
  pull-requests: write

steps:
  - uses: Siddhant-K-code/agent-trace@v0.166.0
    with:
      config: .agent-evals.yaml
      baseline: .agent-evals-baseline.json
      tolerance: "0.05"
```

The Action runs the direct `eval` on the latest session in `trace-dir`. Save
its baseline with `agent-strace eval --save-baseline .agent-evals-baseline.json`
and commit the file. The Action compares a criterion only when the baseline
holds its name, and `eval ci --save-baseline` writes scorer names, so do not
use that file here. `.agent-traces/` ignores itself in git, so commit a session
with `git add -f`, or restore sessions into `trace-dir` before the step. See
[examples/ci/agent-eval.yml](https://github.com/Siddhant-K-code/agent-trace/blob/main/examples/ci/agent-eval.yml) for a full
workflow.

| Input | Default | Description |
|---|---|---|
| `config` | `.agent-evals.yaml` | Eval config file. With `run-eval: auto`, the eval runs only when this file exists. |
| `baseline` | none | Baseline scores file for regression gating |
| `save-baseline` | none | Path to write current scores as a new baseline |
| `tolerance` | `0.05` | Max allowed score regression (0.0 to 1.0) |
| `trace-dir` | `.agent-traces` | Session storage directory |
| `python-version` | `3.12` | Python version |
| `install-extras` | none | Optional extras, e.g. `openai,anthropic` |
| `agent-strace-version` | none | CLI version to install from PyPI, e.g. `0.108.1`. Overrides the version taken from the Action ref. Use a version no older than the Action ref: the Action's scripts pass review flags that older versions reject, and the check then ends in error. |
| `post-pr-comment` | `auto` | Post or update the structured session summary on the PR. `auto` posts on `pull_request` and `pull_request_target` events when `github-token` is set; a comment it cannot post is a warning and leaves the result unchanged. `true` posts on any event and fails the step when the comment is not posted. `false` never posts. A pull request from a fork, or a run with nothing to post, gets a notice and no comment, also with `true`. Any other value fails the step. With `review`, also posts when no session exists but a review note or Entire checkpoints were read, [external evidence shows agent involvement](review.md#github-action), or the `review-disclosure` check fails |
| `github-token` | `${{ github.token }}` | Token for PR comments, with `publish-pr-artifact` to publish to the pull request's Artifacts tab, in a [merge queue](review.md#merge-queues) to read the pull request a `gh-readonly-queue/*` branch tests, with `cognitive-debt-team` to read the reviews of merged pull requests, with `review-ci-checks` to read check runs and commit statuses, and with `review-approvals` to read the pull request's reviews. The workflow token needs `pull-requests: write` to comment or publish and `pull-requests: read` to read reviews. |
| `run-eval` | `auto` | Run `agent-strace eval`. `auto` runs it only when the `config` file exists, `true` always runs it, `false` never does. Any other value fails the step. |
| `upload-traces` | `auto` | Upload `trace-dir` as the `agent-traces` artifact. `auto` uploads only when the eval runs, so a job without the eval uploads no raw traces. `true` uploads on every run, as earlier versions did. `false` never uploads. Any other value fails the step. |
| `review` | `true` | Run `agent-strace review` and fail the step per the threshold. With `post-pr-comment`, the table is added to the single PR comment. `false` skips it. Any other value fails the step. |
| `review-fail-on` | none | Statuses that fail the check. Empty uses the config file, then `missing`. |
| `review-min-confidence` | none | Lowest confidence that can fail. Empty uses the config file, then `medium`. |
| `review-commits` | none | Revision range, such as `origin/main..HEAD`, passed as `--commits` to the check and to cognitive debt. Needs `fetch-depth: 0`. The check reads [external evidence](evidence-health.md#external-evidence) from it, and the disclosure check reads its commit messages. Empty in a `merge_group` run, it is the event's `base_sha..head_sha` when both commits are in the clone; see [merge queues](review.md#merge-queues). Fetches `refs/notes/ai` from the PR head repository for the [git-ai notes](git-ai-and-agent-trace.md#ci-fetch-the-notes), and the Entire checkpoints its trailers name, unless `review-fetch-agent-refs` is `false`. |
| `review-fetch-agent-refs` | `auto` | With `review` and `review-commits`: read-only fetch of agent evidence refs from the PR head repository, `refs/notes/ai` and the Entire checkpoints that `Entire-Checkpoint` trailers in the range name, so the check reads the checkpoints when no agent-trace session is linked. It grades their sessions like agent-trace sessions, so their findings can fail the check per the threshold. See [evidence order](review.md#evidence-order). `auto` and `true` fetch; `true` without `review-commits` adds a notice. `false` fetches neither. A range over 500 commits adds a notice and skips the checkpoints. A failed fetch never fails the job; any other value fails the step. |
| `review-otel-logs` | none | Claude Code OpenTelemetry logs export in the workspace (OTLP JSON or JSON Lines), passed as `--otel-logs` to the check for external evidence. Reported, not graded. |
| `review-agent-trace-records` | none | Agent Trace records file, passed as `--agent-trace-records` to the check and to cognitive debt |
| `review-note` | `true` | With `review` and no session in `trace-dir` linked to the PR: fetch `refs/notes/agent-strace` from the PR head repository and use the [review note](review.md#review-notes). Its findings were reported by the author's machine and are unsigned. `false` turns this off. Any other value fails the step. |
| `review-disclosure` | none | With `review`: `off`, `report`, or `check`, the [disclosure check](review.md#disclosure). `check` also fails on `evidence_not_declared` or `agent_signoff`. Empty uses the config file, then `off`. |
| `review-strict-links` | `false` | With `review`: `true` passes `--strict-links`, so a session linked only by time, on another branch, on the PR branch without writing its files (`branch_unverified`), or in a repository not known to be this one is refused, not reviewed. See [strict links](review.md#strict-links). Any other value than `true` or `false` fails the step. |
| `review-ci-checks` | `false` | With `review`: `true` passes `--ci-checks` to the check, so it also reads the check runs and commit statuses on the pull request's head commit. Give the job `checks: read` and `statuses: read`, and run it after the test jobs with `needs:`; otherwise CI reads as pending. See [check test claims against CI](review.md#check-test-claims-against-ci). Any other value than `true` or `false` fails the step. |
| `review-coverage` | none | With `review`: coverage report in the workspace, passed as `--coverage` to the check and its pull request comment, so changed source files with zero executed lines make validation `partial`. Write it in the same job or download it from the test job. See [find changed files no test ran](review.md#find-changed-files-no-test-ran). |
| `review-approvals` | `false` | With `review`: `true` passes `--approvals` to the review run that writes `change-record.json`, so the record's `approval` block holds the pull request's GitHub approvals and whether one of the head is independent. An approval that a tool call of a linked session submitted is marked and never counts as independent. The review comment shows elapsed minutes, diff size and feedback for approvals on that head. Give the job `pull-requests: read` and `contents: read` for comparisons of earlier commits. Approvals usually come after the pull request opens, so run it on `merge_group` or on `pull_request_review` with `types: [submitted]`. Never changes the check result. See [approvals](review.md#approvals). Any other value than `true` or `false` fails the step. |
| `review-attest` | `false` | With `review`: `true` signs `change-record.json` with [`actions/attest`](https://github.com/actions/attest) after the check writes it, so an auditor can check that the file is the one a workflow run in this repository wrote. The subject is the record file; the predicate holds only the record's schema and digest, the change it covers and the gate's result, threshold and failing checks. Give the job `id-token: write` and `attestations: write`. Not on GitHub Enterprise Server, and private or internal repositories need GitHub Enterprise Cloud. On a public repository the attestation is public. Pull requests from forks, or whose head repository is unknown, as after the fork was deleted, are skipped with a notice on every event. A review that writes no change record adds a notice and attests nothing. Runs when the check fails too. A failed attestation fails the step, and so the job, and never changes `review-result`. See [sign the change record](review.md#sign-the-change-record). Any other value than `true` or `false` fails the step. |
| `publish-pr-artifact` | `false` | With `review`: `true` passes `--pr-artifact` to the Markdown review run, so `review.md` is also published to the pull request's Artifacts tab (GitHub public preview) as `agent-trace review`, tied to the head commit the run reviewed, with the recorded checks and the files changed after them. Next to it, `agent-trace evidence packet` is the interactive, privacy-minimized evidence packet of the first linked session, as HTML. Neither holds a prompt, command string or tool output. When the head moved on before the run published, it publishes nothing and adds a notice. Needs `pull-requests: write`. Runs on `pull_request`, `pull_request_target`, `pull_request_review` and `pull_request_review_comment` events and skips forks, with a notice. A report it cannot publish is a warning and never changes the check result; the PR comment and workflow artifacts are unchanged. See [Artifacts tab](review.md#artifacts-tab). Any other value than `true` or `false` fails the step. |
| `cognitive-debt` | `auto` | With `review`: `false` skips the report, `report` adds it, `check` also fails unless the result is a pass. `unknown` is never a pass. `auto` is `false` on `pull_request`, `pull_request_target` and `merge_group` and `report` on other events: cognitive debt reads GitHub reviews of merged pull requests only, so before merge it cannot see the review. Run it on the default branch after merge, or use `cognitive-debt-team` on a schedule. Any other value fails the step. |
| `cognitive-debt-team` | `false` | `true` runs the [team cognitive debt report](cognitive-debt.md#team-view-in-ci) instead of the eval, the review and the PR comment: the commits on the checked-out branch in `cognitive-debt-window`, the Entire checkpoints their trailers name (imported into `trace-dir`), the git-ai notes in `refs/notes/ai` and `review-agent-trace-records`, grouped by repository. Writes the JSON, the badge and the job summary, and never fails on debt. Needs `fetch-depth: 0`, `contents: read` and `pull-requests: read`. For `schedule` and `workflow_dispatch`; on a pull request it warns that it cannot see the review. `review-fetch-agent-refs: false` skips the fetch. Any other value fails the step. |
| `cognitive-debt-window` | `30d` | With `cognitive-debt-team`: the reporting window, passed as `--since`. A duration such as `30d` or an ISO date before now; any other value fails the step. |
| `import-claude-action` | none | Execution file of a [Claude Code GitHub Action](ci-agents.md#claude-code-github-action) run, the `execution_file` output of `anthropics/claude-code-action`. Imported into `trace-dir` with `import --claude-action` before the eval, the review and the PR comment. The file exists only in the job that ran Claude: in another job, download it as an artifact first. A path with no file is a warning; a file that cannot be imported fails the step. Not used with `cognitive-debt-team`. |

| Output | Description |
|---|---|
| `passed` | `true` if all scorers passed, `false` if one failed; empty if the eval did not run |
| `summary-path` | Path to the eval step's summary file (`$GITHUB_STEP_SUMMARY`), which holds the eval table; empty if the eval did not run or failed |
| `review-passed` | `true` or `false` when `review` ran; empty otherwise. With `post-pr-comment: "true"`, a comment that was not posted makes it `false` while `review-result` stays `pass`. |
| `review-result` | `pass`, `fail`, or `error` when `review` ran |
| `review-markdown-path` | Path to `review.md` on the runner |
| `review-json-path` | Path to `review.json` on the runner |
| `review-junit-path` | Path to `review.junit.xml` on the runner: the review as JUnit XML, with a failure exactly when `review-result` is `fail`. Empty if `review` did not run or ended in error. See [gate merges on any forge](review.md#gate-merges-on-any-forge). |
| `change-record-path` | Path to `change-record.json` on the runner: the `agent-strace-change-record/v1` record of the pull request. Empty if `review` did not run or ended in error. See [change record](review.md#change-record). |
| `change-record-attestation-url` | With `review-attest`, the URL of the change record's attestation; empty if it was not attested |
| `change-record-attestation-id` | With `review-attest`, the ID of the change record's attestation; empty if it was not attested |
| `change-record-bundle-path` | With `review-attest`, path to `change-record.sigstore.json`, the attestation's Sigstore bundle, uploaded with the record in `agent-trace-pr-review`; empty if it was not attested |
| `review-evidence` | `linked`, `weak`, or `none`: how the reviewed sessions were linked. Empty if `review` did not run. See [evidence](review.md#evidence). |
| `evidence-packet-path` | Path to the metadata-only evidence packet; empty if not generated |
| `cognitive-debt-json-path` | Path to the schema v1 cognitive debt JSON, for the review session or the `cognitive-debt-team` report; empty if not generated |
| `cognitive-debt-badge-path` | Path to the Shields endpoint JSON, for the review session or the `cognitive-debt-team` report; empty if not generated |
| `cognitive-debt-status` | `clean`, `partial`, `above_threshold`, `unknown`, or empty |
| `cognitive-debt-result` | `pass`, `fail`, or `unavailable`; empty when `cognitive-debt` is off, as `auto` is on pull request and merge queue events, and with `cognitive-debt-team` |
| `artifacts-dir` | Directory with the PR evidence files, or the `cognitive-debt-team` files |
| `evidence-artifact-url` | URL of the `agent-trace-pr-evidence` artifact; empty if not uploaded |
| `pr-artifact-url` | With `publish-pr-artifact`, the page of the `agent-trace review` artifact in the pull request's Artifacts tab; empty if it was not published |
| `pr-artifact-packet-url` | With `publish-pr-artifact`, the page of the `agent-trace evidence packet` artifact in the pull request's Artifacts tab; empty if it was not published |

The Action ref you pin decides the CLI version:

| Ref in `uses:` | CLI installed |
|---|---|
| Release tag `vX.Y.Z` | `agent-strace==X.Y.Z` from PyPI. Right after a release PyPI can lag, so the step retries for about 45 seconds, then installs the Action checkout of that tag. |
| Branch, commit SHA, other tag, or `uses: ./` | The Action checkout, so the code matches the ref |
| Any ref, with `agent-strace-version` set | That version from PyPI. The step fails if it is not installable. It must be no older than the Action ref. |

The step logs the source and version it installed. It never installs an
unpinned `agent-strace`.

When the eval step runs, the trace directory is uploaded as the `agent-traces`
artifact, also when the eval fails. It can hold prompt and tool content. A
job without the eval (no eval config, or `run-eval: "false"`) does not upload
it. Set `upload-traces` to `true` to upload it on every run, or `false` to
never upload it.
With `review`, the evidence packet and cognitive debt files are uploaded as
`agent-trace-pr-evidence`, and `review.json`, `review.md`, `review.junit.xml`
and `change-record.json`, with `review-attest` also `change-record.sigstore.json`,
as `agent-trace-pr-review`. With `cognitive-debt-team`, the team JSON and badge
are uploaded as `agent-trace-cognitive-debt-team`. See [review.md](review.md#github-action)
and [keeping the change record after artifacts expire](review.md#keeping-the-change-record).

[Marketplace listing](https://github.com/marketplace/actions/agent-trace-eval)

---

<a id="session-capture"></a>

## Capture sessions

### `setup`

`agent-strace setup --cli codex --verify` reports configured hooks and
[saved user approvals](setup.md#reading-the-trust-check) separately. Approval
status is advisory. Use `--verify --live` to inspect a recorded session.

```
agent-strace setup [--cli claude|codex|gemini|cursor|copilot|copilot-cloud|opencode|all]
                    [--redact | --no-redact] [--code-state] [--global] [--verify]
                    [--live] [--session SESSION_ID]
                    [--managed [--executable PATH]]
agent-strace setup --disable-here | --enable-here
agent-strace setup --git-trailer [--verify]
```

For Codex, save custom hooks before setup replaces `hooks.json`. Then [review and enable the hooks](setup.md#trust-the-hooks-and-verify-capture) in **Settings > Hooks** in the app or `/hooks` in the terminal. `codex exec` silently skips untrusted hooks.

Print or install hooks config for supported agent CLIs. `--cli claude` prints Claude Code settings JSON for `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`); `--cli codex` writes `$CODEX_HOME/hooks.json` or `~/.codex/hooks.json`, the directory Codex reads (a set `CODEX_HOME` must already exist; `CODEX_CONFIG_DIR` is ignored), first preserving an existing file once as `hooks.json.agent-strace.bak`, unless an enabled agent-trace Codex plugin in `$CODEX_HOME/config.toml` already registers the hooks, in which case it writes nothing, prints the plugin path and how to remove it, and says that it did not apply a given `--redact`, `--no-redact` or `--code-state` (see [codex-plugin.md](codex-plugin.md#duplicate-hook-avoidance)); `--cli gemini` writes a Gemini CLI extension under `$GEMINI_CLI_HOME/.gemini/extensions/agent-strace` or `~/.gemini/extensions/agent-strace`, the directory Gemini CLI loads (`GEMINI_CONFIG_DIR` is ignored); `--cli cursor` writes `.cursor/hooks.json` or `$CURSOR_CONFIG_DIR/hooks.json` for Cursor, now the Grok Build desktop app (the `grok` terminal UI skips these hooks by default and records through the `--cli claude` hooks instead), merging into an existing file as `--global` does: it keeps other keys and every hook that does not run `agent-strace hook`, replaces the agent-strace hooks already there, backs the file up once as `hooks.json.agent-strace.bak` before the first change, and, when the file is not valid JSON or has a `hooks` value of the wrong shape, exits 1 and writes nothing for any agent; `--cli copilot` writes `$COPILOT_HOME/hooks/agent-strace.json` or `~/.copilot/hooks/agent-strace.json`, unless an enabled agent-trace Copilot CLI plugin under `installed-plugins` already registers the hooks, in which case it writes nothing, prints the plugin path, and says that it did not apply a given `--redact`, `--no-redact` or `--code-state`; `--cli copilot-cloud` writes `.github/hooks/agent-strace.json` and `.github/hooks/agent-strace-cloud.sh` at the root of the current git repository (outside one, in the current directory, with a warning) for Copilot cloud agent, prints the hooks JSON, and prints an optional `copilot-setup-steps.yml` without writing it (partial and unverified coverage; see [copilot-cloud-agent.md](copilot-cloud-agent.md)); `--cli opencode` writes the OpenCode plugin to `$OPENCODE_CONFIG_DIR/plugins/agent-trace.js`, `$XDG_CONFIG_HOME/opencode/plugins/agent-trace.js` or `~/.config/opencode/plugins/agent-trace.js`, first preserving a different file it did not write once as `agent-trace.js.agent-strace.bak`, and prints an `opencode.json` MCP entry for `agent-strace mcp` without writing it (see [setup.md](setup.md#opencode)); `--cli all` configures all supported local CLIs and excludes `copilot-cloud` and `opencode`. Restore Codex with `cp ~/.codex/hooks.json.agent-strace.bak ~/.codex/hooks.json` (use `$CODEX_HOME` when set), and Cursor with `cp .cursor/hooks.json.agent-strace.bak .cursor/hooks.json` (use `$CURSOR_CONFIG_DIR` when set); repeated setup runs do not overwrite a backup. The Grok Build desktop app also runs Claude Code hooks by default, so `--cli cursor`, `--cli claude` (also with `--verify`) and `--cli all` warn when it would run both hook sets and record each session twice, and say how to turn off its Claude Code import (see [setup.md](setup.md#recording-one-session-twice)). Secret redaction is enabled by default; use `--no-redact` only for trusted local traces. Amp has no `--cli` value: to record Amp threads, add the project plugin in [amp.md](amp.md#record-threads).

`--global` writes user-level hooks for every agent, including OpenCode, that record only inside git repositories and step aside where a repository has its own agent-strace hooks; `--disable-here` and `--enable-here` turn them off and on again for the current repository (see [Global setup](setup.md#global-setup)).

| Flag | Default | Description |
|---|---|---|
| `--cli PROVIDER` | `claude` (`all` with `--global`) | Configure `claude`, `codex`, `gemini`, `cursor`, `copilot`, `copilot-cloud`, `opencode`, or `all` (`all` excludes `copilot-cloud`, and `opencode` unless `--global` is given) |
| `--verify` | off | Read-only check of installed hooks and the agent-trace CLI version; requires `--cli codex` or `--cli claude`; returns non-zero if incomplete or hooks are disabled; does not capture events. With `--global`, any `--cli` value except `copilot-cloud`: reports per agent what records in the current directory and why, and returns non-zero when the [settings file](setup.md#turning-global-hooks-off) cannot be read (see [Checking what records](setup.md#checking-what-records)). With `--cli codex`: **Codex user-level** hooks in `$CODEX_HOME` or `~/.codex`, or instead the hooks of an agent-trace Codex plugin that `config.toml` enables (with a warning when `hooks.json` also has agent-trace hooks, so every event is recorded twice), and the `config.toml` `[features]` hooks flag; also fails if a set `CODEX_HOME` is not an existing directory; skips Codex profiles, `-c` overrides, and project, system, or managed config layers. With `--cli claude`: **Claude Code user settings** hooks, plus hook-disabling settings and agent-trace hooks in project, local, and managed settings (see [setup.md](setup.md)) |
| `--live` | off | With `--verify`, run the static setup check and then inspect the newest recorded session whose hook evidence matches the requested provider. Reports the session, capture method, event types, boundaries, redaction, evidence health, and packaged capture-matrix gaps. Returns non-zero when matching reviewable evidence is unavailable. Supports `claude` and `codex` only and never starts a provider process |
| `--session SESSION_ID` | newest matching | Select a session ID or prefix for `--verify --live` instead of automatic newest-provider selection |
| `--redact` | on | Explicitly enable secret redaction in generated hook commands |
| `--no-redact` | off | Disable automatic secret redaction in generated hook commands |
| `--code-state` | off | Also record which code each test or check ran on. Adds `--code-state` to the hook that runs before a tool. See [Code state around checks](setup.md#code-state-around-checks). Not allowed with `--managed` or `--cli copilot-cloud`, and not applied where an agent-trace plugin registers the hooks |
| `--global` | off | Install hooks for every agent, or the `--cli` agent, at user level with `hook --scope user`. They record only inside git repositories, skip repositories that are turned off or have their own agent-strace hooks, and drop an event another agent-strace hook for that agent just recorded. Merges into `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`) and `~/.cursor/hooks.json` (`CURSOR_CONFIG_DIR` is ignored) and backs each up once as `<name>.agent-strace.bak`; writes nothing if any file cannot be merged. Cannot be combined with `--managed`, `--cli copilot-cloud` or `--live`. See [Global setup](setup.md#global-setup) |
| `--disable-here` | off | Turn global hooks off in the current git repository with `git config --local agent-trace.enabled false`. Outside a git repository, exits 1 and prints a `folders` rule to add instead. Also exits 1 when a rule that takes precedence keeps global hooks on. Cannot be combined with `--global`, `--cli`, `--verify`, `--managed`, `--redact`, `--no-redact` or `--code-state` (exit 2); earlier versions ignored the last three |
| `--enable-here` | off | Remove `--disable-here` for the current git repository, setting `agent-trace.enabled` to `true` when a settings rule or global git config would still turn it off. Outside a git repository, exits 1. Cannot be combined with `--global`, `--cli`, `--verify`, `--managed`, `--redact`, `--no-redact` or `--code-state` (exit 2); earlier versions ignored the last three |
| `--managed` | off | Print machine-wide hooks for Copilot CLI policy (`/etc/github-copilot/policy.d/agent-strace.json`, or `C:\ProgramData\GitHub\Copilot\policy.d\` on Windows) or a Claude Code managed settings drop-in (`managed-settings.d/agent-strace.json`), and print the target path on standard error. Writes nothing. Hooks run an absolute `agent-strace` path in exec form with `hook --metadata-only`. Requires `--cli copilot` or `--cli claude`; `--no-redact` is rejected. With `--verify`, read-only check of the installed managed files: root ownership and permissions (POSIX), one metadata-only hook per event, managed `disableAllHooks`, and the executable version; warns on user-level agent-trace hooks and an enabled agent-trace Copilot CLI plugin. `--live` works with `--cli claude` only. See [Platform-team install](platform-install.md) |
| `--executable PATH` | `agent-strace` on `PATH` | With `--managed`, the absolute path the hooks run |
| `--git-trailer` | off | Opt-in: install a git `prepare-commit-msg` hook in the current git repository that appends an `Agent-Strace-Session: <session-id>` trailer for each active session in this worktree that wrote a staged file (see [How sessions are linked](review.md#how-sessions-are-linked)). Installs in the repository's Git directory, shared by linked worktrees by default. See the installation and removal notes below. Set `AGENT_STRACE_BIN` if GUI or IDE commits run without `agent-strace` on `PATH` (on Windows, use a forward-slash path to the executable or wrapper script). With `--verify`, checks read-only whether the hook is installed (exit 0 installed, 1 otherwise). Plain `setup --cli claude --verify`, `setup --cli codex --verify`, and `setup --verify --global` also print a `git trailer:` status line without changing their exit codes. Outside a git repository exits 1; combining with `--global`, `--managed`, `--disable-here`, `--enable-here`, `--live`, `--cli`, `--redact`, `--no-redact`, or `--code-state` exits 2 |

`setup` exits 0 on success, 1 when it cannot write or merge a file or a check fails,
and 2 when flags conflict, such as `--live` without `--verify` or
`--managed --cli codex`.

**Commit trailers and privacy.** The trailer is part of the commit message.
Once you push the branch, anyone who can read the repository can see the
session ID. In a public repository the ID is public. Removing the hook
leaves existing IDs in Git history. `git commit --no-verify` does **not**
skip `prepare-commit-msg`.

The hook looks for sessions named by `.active-session*` markers in
`.agent-traces/` at the worktree root and in directories leading to staged
files. Set `AGENT_TRACE_DIR` to use a single store instead. An ended
session is ignored even if its marker remains.

`setup --git-trailer` runs an existing executable hook first and is safe to
repeat. It exits 1 for global or system `core.hooksPath` settings and for
hook directories outside this repository's Git metadata, including
working-tree paths such as `.husky` and `.husky/_`. For a hook manager,
add this line to your own repository hook (for Husky, the user script
`.husky/prepare-commit-msg`, not a generated stub).

```sh
agent-strace hook prepare-commit-msg "$@"
```

To turn it off, remove that line if you added it by hand. For an automatic
installation, find the hooks directory with `git rev-parse --git-path hooks`
from the worktree root. Delete the installed `prepare-commit-msg` there and,
if present, rename `prepare-commit-msg.pre-agent-strace` back to
`prepare-commit-msg`.

Use the full live verification after recording one harmless local session:

```bash
agent-strace setup --cli claude --verify --live
agent-strace setup --cli codex --verify --live
```

The static configuration result and the recorded-evidence result are printed
separately. Missing or stale setup, unsupported providers, no matching session,
empty or unreadable evidence, provider mismatch, and `unknown` or `invalid`
evidence health return non-zero with a diagnostic. See
[live capture verification](setup.md#live-capture-verification).

### `health`
```
agent-strace health [session-id] [--format text|json] [--tool-evidence]
                    [--commits RANGE] [--otel-logs FILE]
                    [--agent-trace-records FILE]
```
Assess the [evidence health](evidence-health.md) of a session (default: the
latest). Text output starts with the status, the session, the provider and the
event count. Then it names the observed event types and the redaction state.
Then it lists observed reasons and provider limitations separately, and names
the capture-matrix entry that was applied and its `verification_status`.

```
Evidence health: partial
Session:   abc123def456ghij
Provider:  claude (from hook events)
Finalized: yes
Events:    6
Types:     session_start 1, session_end 1, tool_call 1, tool_result 1, user_prompt 1, assistant_response 1
Redaction: on (recorded at session start)
Redacted:  1 of 6 events
```

| Status | Exit code |
|---|---|
| `healthy`, `partial` | 0 |
| `unknown`, `invalid` | 1 |

A missing session, an empty store or an unreadable session also exits 1.
`partial` passes because some providers can never be `healthy`: every entry
declares known gaps, so their sessions are at least `partial`.

| Flag | Description |
|---|---|
| `--format text\|json` | Output format (default: `text`) |
| `--tool-evidence` | List each tool call, its linked result or error, and whether the trace kept the reply |
| `--commits RANGE` | Git revision range, such as `origin/main..HEAD`, to read `Entire-Checkpoint`, `Agent-Logs-Url`, `Claude-Session`, `Amp-Thread-ID`, `Assisted-by`, `Generated-by` and `Made-with` trailers, agent co-authors, Copilot cloud agent authors, Google Jules authors and committers, and aider name suffixes from |
| `--otel-logs FILE` | Claude Code OpenTelemetry logs export (OTLP JSON or JSON Lines) to read `safety_event` from |
| `--agent-trace-records FILE` | [Agent Trace](git-ai-and-agent-trace.md) records (one record, a JSON array, or JSON Lines) to read line attribution from |

Use `agent-strace health --tool-evidence` to find calls with gaps. Numbers
count **all** events in stored order, starting at 1. The extra rows use
only these positions and fixed labels. A session with no tool call prints
`no tool calls recorded`.

```
Tool evidence (events numbered from 1):
  call #3: result #5 (reply omitted)
  call #4: error #6
  call #7: missing
  call #8: ambiguous
```

The rows link a result or error to an earlier call by
`parent_id` or a unique `tool_use_id`. A matching tool name alone never
links events. `missing` means no valid link was found so far, including when
the only result came before the call. `ambiguous` means multiple outcomes,
conflicting IDs or duplicate IDs prevented a unique match. When present on
both events, session IDs, tenant IDs and tool names must agree. Recorded
sequence numbers must be unique and the call's must precede the reply's.
A conflicting link or a second reply, even one with an invalid time,
rules out a separate match for the same call. A `tool_use_id`
cannot override an explicit parent that names a different or unknown call.
Health still checks `parent_id` separately, so a link by `tool_use_id` alone can
appear alongside `unpaired_tool_call`. The flag leaves the status, reasons
and exit code unchanged.

For a linked result, `omitted` means metadata-only capture, `content_omitted`
set to true or an `[OMITTED]` marker. `truncated` requires `output_truncated`
or `truncated` set to true, or the hook suffix `... (truncated)`. Otherwise
the reply is `recorded` if any of `result`, `output`, `content_preview`,
`stdout` or `stderr` has a value, and `absent` if all are missing, null or
empty. A recorded reply can still be redacted or incomplete. A result event
alone does not establish that the tool succeeded or that its reply was used.

`--commits` and `--otel-logs` add [external evidence](evidence-health.md#external-evidence)
signals after the health result. Each signal has a source, a status
(`present`, `missing`, `unpushed` or `inconclusive`) and a confidence. They are
reported, not graded: they never change the status, the reasons or the exit
code. A range git cannot read is reported as an inconclusive signal. A range
that is not a revision expression exits 2.

`--commits` also reads [git-ai notes](git-ai-and-agent-trace.md) when the clone
has `refs/notes/ai`, and `--agent-trace-records` adds one more signal. Both
report AI, mixed, human and unknown line counts.

```
External evidence (commits origin/main..HEAD):
  - Entire checkpoint 01JD4S7Y2V9Q8M3K5N6P7R8T0W: unpushed (high). Trailer present in 1 commit, not pushed: the checkpoint ref is local and waiting in Entire's push queue.
  - Copilot agent logs: missing (high). No Agent-Logs-Url trailer and no Copilot cloud agent author or co-author; 3 commits read.
  Reported, not graded: never changes a status or the exit code.
```

Each reason has a `kind`:

- `observed`: found in the recorded events, such as `missing_session_end`,
  `unpaired_tool_call` or `session_active`.
- `provider_limitation`: declared for the provider in the packaged
  [capture matrix](capture-matrix.md), never inferred from the trace. Every
  `known_gaps` entry is listed verbatim, followed by one line for each
  `coverage` capability marked `unavailable`. `provider_defined` coverage adds
  no line. When the entry lists `events_before_start` and only those event
  types precede the first session start, `declared_events_before_session_start`
  replaces the observed `events_before_session_start`. GitHub Copilot CLI
  declares `user_prompt`, because it sends the first prompt before its session
  start. When the entry lists `results_without_requests`, result events of
  those types with no `parent_id` are reported once as
  `declared_results_without_requests` instead of one orphan each. Codex
  declares `llm_response`.

The provider comes only from hook-written evidence: the `session_start` and
stop events the hooks record, or the metadata the hooks write when a session's
first hook was not SessionStart. Names set with `record --name`, the SDK or an
importer are not used. A session read from an
[Entire checkpoint](evidence-health.md#entire-checkpoints), whose
`session_start` mode is `entire-checkpoint`, applies the `entire` entry when no
hook evidence names a provider. An imported [Amp thread](#amp-threads) always
applies the `amp-export` entry, also when hooks later add to it. When no matrix entry applies, no provider
limitations are assessed and a note says why. This covers sessions recorded by
the MCP proxy, exec wrapper or SDK, other imported sessions, providers without
an entry (Gemini CLI, Cursor, Amp) and sessions whose events name more than one
provider.

For a session read from an Entire checkpoint, `health` also checks the
signature on each checkpoint the session names, in the current clone, and
reports one state per checkpoint under `checkpoint_signatures` in JSON and
"Checkpoint signatures" in text. The head commit it compares keys with is
picked as in `review`: the pull request head in a pull request job, else the
end of `--commits`, else `HEAD`. The state never changes the status, the
reasons or the exit code. See
[Checkpoint signatures](review.md#checkpoint-signatures).

Whether the session has finished:

- Finished when its metadata records a usable end time.
- Active when the matrix marks `session_end` as captured for the provider and a
  hook active-session marker still names the session. Active sessions report
  `session_active` instead of `missing_session_end`. A crashed session can
  leave its marker behind and keep reading as active.
- Otherwise not known, and a missing end marker is reported as observed.

Codex installs made before setup registered its `SessionEnd` hook never end a
session, so those sessions keep their markers and read as active.
[Update the Codex hooks](setup.md#upgrading-codex-hooks) and verify a new session.

A resumed or compacted session is assessed as one session. See
[session boundaries](evidence-health.md#session-boundaries).

Event types and redaction are reported as facts. They never change the status,
the reasons or the exit code.

- Event types are counted per type, in a fixed order. Only types present in
  the trace are listed.
- The redaction mode comes from the `session_start` events that hooks, the
  Copilot and Codex transcript imports, the Entire checkpoint reader and the
  Claude Code Action and Amp thread imports write.
  Each one records `redaction` as `on` or `off`, including resume and compact
  starts. The mode is `on` or `off` when every session start recorded the same
  value, `mixed` when they differ or only some recorded it, and `not_recorded`
  when none did. Sessions recorded before hooks wrote the field and sessions
  captured by the MCP proxy, exec wrapper, SDK or another importer read as
  `not_recorded`. When a session's first hook was not SessionStart, that
  implicit start counts as `not_recorded`, so a later resume or compact start
  makes the session `mixed`. A startup session start replaces that metadata,
  as GitHub Copilot CLI does after its first prompt. The mode is not recorded
  for each event.
- The redacted count is the number of events whose `redacted` flag is set,
  counted as `share --dry-run` counts them. Redaction sets the flag only when it
  changed something, so zero redacted events does not prove that redaction was
  on. Redacted session metadata is reported separately.

`health` also says whether the hook settings changed since the previous session
of the same agent in the same directory. Each `session_start` a hook writes,
except for Amp, records `hook_config`: the agent's hook config files that hold hook settings,
in the project and for the user, with a digest and whether an agent-strace
entry is in them.

```
Hooks:     changed since session abc123def456ghij
  - .claude/settings.json: the agent-strace entry is gone
  - ~/.claude/settings.json: hook settings added
```

- On a copy a collector received in the metadata tier, the hook file paths,
  digests and directory are `[OMITTED]`. `health` then prints `not compared`
  instead of a comparison, and the JSON has `"omitted": true` with
  `compared_with` `null` and no changes.
- The digest covers only the settings that decide which hooks run. A permission
  Claude Code saves in the same file is not a change.
- A resumed session also compares its own starts.
- Files an administrator owns are not listed. `setup --managed --verify` checks
  those.
- This is a fact too, and never changes the status or the exit code. When no
  agent-strace hook runs any more, no session is recorded either. To check the
  current files, run `setup --verify`.

`health` also lists the files that git says changed during the session and that
no file event names, from the [working tree](#recorded-working-tree) the hooks
record when the session starts and ends.

```
Files:     1 file changed with no file event
  - invoice.py (+7 -4)
```

- The change was made by a shell command, a script, another program or a
  person. The trace does not say which.
- `deleted` after a path means the file was deleted, and `shell redirect` means
  a recorded shell command names it as a `>` or `tee` target. After 20 files, a
  last line says how many more. `--format json` lists them all.
- It prints `not compared` when a state is missing, such as for a session that
  has not ended, with the reason when a hook recorded one.
- This is a fact, and never changes the status or the exit code.

`--format json` prints the evidence-health result and the inputs supplied to it:

| Key | Contents |
|---|---|
| `status`, `reasons`, `provider`, `capture_method`, `capture_matrix_version`, `observed_start`, `observed_end`, `event_count`, `schema_version` | The evidence-health result. Each reason has `code`, `message`, `kind` and `event_id` |
| `session_id` | The resolved session |
| `session_finalized` | `true`, `false` (active) or `null` (not known) |
| `provider_source` | `hook_events`, `hook_metadata`, `checkpoint_import` (an Entire checkpoint session), `action_output_import` (a Claude Code Action run), `thread_export_import` (an imported Amp thread) or `null` |
| `event_types` | Count of each observed event type, such as `{"session_start": 1, "tool_call": 2}`. Empty when the session has no events |
| `tool_evidence` | Only with `--tool-evidence`. One row per call in order, or `[]` if none. Each has `call_event`, `outcome` (`recorded_result`, `recorded_error`, `missing`, `ambiguous`), `outcome_event` (event number or `null` without a match), and `reply` (`omitted`, `truncated`, `absent` or `recorded` for results, otherwise `null`) |
| `redaction` | `mode` (`on`, `off`, `mixed` or `not_recorded`), `session_start_modes` (`on`, `off` or `not_recorded` for each session start in order: the implicit start first when the first hook was not SessionStart, then each `session_start` event), `redacted_event_count` and `metadata_redacted` |
| `hook_config` | Only when the session's hooks recorded it, even if this copy omits it: `compared_with` (the earlier session, or `null`), `changes`, each with `path` and `change` (`changed`, `added`, `removed` or `agent_strace_entry_removed`), and `omitted` (`true` only on a metadata-tier copy that omits the hook file paths, digests or directory) |
| `working_tree` | Only when the session's hooks recorded it: `compared` (`true` when an end was compared with its start), `unavailable` (why not, or `null`) and `unrecorded_change`, each with `path`, and `added` and `removed`, `deleted` or `shell_target` when they apply |
| `capture_matrix` | `schema_version`, `version` (SHA-256 of the packaged matrix), the `entry` applied or `null`, its `blind_spots` (`source`, `text`, and `capability` for coverage lines) and a `note` when no entry was applied |
| `external` | Only with `--commits`, `--otel-logs` or `--agent-trace-records`: `commits`, `otel_logs` (file name), `agent_trace_records` (file name), `graded` (always `false`), `shows_agent` (see [agent involvement](evidence-health.md#agent-involvement)) and `signals`, each with `source` (`entire_checkpoint`, `copilot_agent_logs`, `claude_session`, `amp_thread`, `assisted_by`, `generated_by`, `made_with`, `agent_coauthor`, `agent_author`, `aider_name`, `claude_code_otel`, `commit_trailers`, `git_ai_notes` or `agent_trace_records`), `subject`, `status`, `confidence`, `detail` and `facts` |
| `checkpoint_signatures` | Only for a session read from an Entire checkpoint: one entry per checkpoint with `checkpoint_id`, `state` (see [checkpoint signatures](review.md#checkpoint-signatures)), `commit`, `key`, `checked_by` (`git`, `github` or `null`), `head_commit` and `reason` |
| `retention_warning` | Only for a Claude Code session when a [retention](#retention) floor (`min_age_days`) is set and Claude Code's `cleanupPeriodDays` is shorter: the warning, which text output prints as a `WARNING:` line after `Session:` |

`capture_matrix_version` is empty when no entry was applied, while
`capture_matrix.version` always names the matrix that was consulted. To list
only the gaps found in the trace:

```bash
agent-strace health <session-id> --format json | jq '.reasons[] | select(.kind == "observed")'
```

### `import`
```
agent-strace import <path>
agent-strace import --grade-firewall <aw_session.jsonl|-> [--format text|json]
agent-strace import --discover [--claude-dir DIR] [--copilot-dir DIR] [--codex-dir DIR]
agent-strace import --enrich [--with-text] <events.jsonl>
agent-strace import --entire [CHECKPOINT_ID ...] [--commits RANGE]
agent-strace import --claude-action <claude-execution-output.json>
```
Import a session log: a Claude Code JSONL transcript, a [GitHub Agentic Workflows](gh-aw.md) `aw_session.jsonl` file, a GitHub Copilot `events.jsonl`, a Codex rollout, the execution file of a [Claude Code GitHub Action](ci-agents.md#claude-code-github-action) run (see [Claude Code GitHub Action runs](#claude-code-github-action-runs)) or an exported [Amp thread](#amp-threads). A Copilot or Codex import builds a full session for runs that had no hooks installed, such as the Copilot app or sessions recorded before [`setup`](#setup); see [Copilot and Codex transcripts](#copilot-and-codex-transcripts). `--enrich` adds what the Copilot hooks cannot see to a session they captured; see [Enriching a Copilot hook session](#enriching-a-copilot-hook-session). `--entire` imports sessions from Entire checkpoints in the git clone; see [Entire checkpoints](#entire-checkpoints).

`--grade-firewall` reads the original gh-aw file or standard input (`-`) and
prints [aggregate firewall grades](gh-aw.md#grade-firewall-evidence-locally).
This mode skips import, storage and telemetry. Only this mode accepts
`--format text` (default) or `--format json`. Exit 0 means a report was
produced, including unavailable measurements.
Unreadable or invalid input exits 1. Conflicting import modes exit 2.

`--discover` lists available sessions in `~/.claude/projects/` (`--claude-dir`), Copilot's `session-state/<id>/events.jsonl` files (`--copilot-dir`, default `$COPILOT_HOME` or `~/.copilot`) and Codex rollouts under `sessions/` and `archived_sessions/` (`--codex-dir`, default `$CODEX_HOME` or `~/.codex`). It reads only each Copilot and Codex file's first line, lists the session's working directory and path, and leaves out Codex Guardian review threads. It lists only regular files, or symlinks to them, and skips entries it cannot read, such as a broken symlink. For a Claude Code session it lists the first 12 characters of the session ID, as the Copilot and Codex lines do, the size and the path of the `.jsonl` file. Earlier versions listed a project directory guessed from the folder name, which was wrong for a path with a `-` in it, and no file path. It does not list Amp threads: export one with `amp threads export`. When it finds no session, it prints `No Claude Code, GitHub Copilot or Codex sessions found.` and exits 1. `--discover` cannot be combined with a path, `--enrich` or `--with-text` (exit 2); earlier versions ignored them. The imported session starts with a `session_start` event, which holds the `cwd` when the log records a working directory.

A file whose first character is `[` and that parses as a Claude Code Action
execution file is read as one, whatever it is called; see
[Claude Code GitHub Action runs](#claude-code-github-action-runs), and so is a
whole [Amp thread export](#amp-threads). For any other file, the first JSON-object line that is not skipped (see below) decides the
format. A gh-aw `aw_session.jsonl` file starts with a `session.format` record;
it is read as described in [Import GitHub Agentic Workflows runs](gh-aw.md),
never as a Claude Code transcript, and a first line shaped like one of its
events (a dotted `type` and a `provenance.component`) is refused for its
missing header. A Codex rollout starts with a `session_meta`
record, and a Copilot `events.jsonl` with a `session.start` record whose
`producer` is `copilot-agent`; both are read as described in
[Copilot and Codex transcripts](#copilot-and-codex-transcripts), whatever
the file is called. A Claude Code log also needs at least one
Claude Code transcript record, a line whose `type` is `user`, `assistant`, `system` or
`summary`. A Claude transcript's other lines, such as
`file-history-snapshot`, are skipped.

For a Claude Code log, the session ID is the first `sessionId` in the log
that is a usable session ID: 1 to 128 ASCII letters, digits, dots, underscores or hyphens, starting
with a letter or digit. When a log with Claude Code records has none, the ID
is the file name without `.jsonl`. When that is not usable either, `import`
exits 1. If the trace
directory already holds a session with that ID, `import` writes nothing,
prints `Session <id> is already imported; nothing written.` with the
session's directory, and exits 0, so importing the same file twice does not
duplicate its events. To import a log again, for example after the Claude
session continued, delete that directory first. Nothing is written until the
whole log has been converted, so a log that fails to import leaves no partial
session behind. For example:

```
$ agent-strace import session.jsonl
Imported session 0a1b2c3d-1111-2222-3333-444455556666
  1 tool calls, 1 LLM requests, 115 tokens
  7 events
  Replay with: agent-strace replay 0a1b2c3d-1111-2222-3333-444455556666
$ agent-strace import session.jsonl
Session 0a1b2c3d-1111-2222-3333-444455556666 is already imported; nothing written.
  To import it again, delete .agent-traces/0a1b2c3d-1111-2222-3333-444455556666 first.
```

Lines that are not JSON objects are skipped, as lines that are not JSON are.
So are lines that are not UTF-8, such as a last line cut mid-character, lines
nested more than 64 levels deep and lines that hold a number too long to
convert. A field of the wrong type reads as absent: for example, message text
that is not a string, or a `durationMs` that is not a finite number of 0 or
more. A `durationMs` that would make the total duration too large to store is
skipped too. Only a whole number of 0 or more counts as tokens. In a Claude
Code log, an entry whose `timestamp` is not an ISO 8601 time from 1970 on,
such as a number, `null` or a time before 1970, is imported with the
timestamp `0.0`.

These errors print one line to stderr, exit 1 and write nothing:

- `Session log not found: <path>`: the log does not exist.
- `Cannot read session log <path>: <reason>`: the log cannot be read, for
  example because it is a directory, a symlink loop or a file you cannot read.
- `Cannot import <path>: no Claude Code transcript records; import reads
  Claude Code transcripts, gh-aw aw_session.jsonl files, GitHub Copilot
  events.jsonl files, Codex rollouts, Claude Code Action execution files and
  Amp thread exports only`: no line is a Claude Code transcript record and the first record is
  not a Copilot or Codex one, for example an empty file or another tool's
  JSONL. Earlier versions imported
  such a file as an empty `claude-code` session, named after the file when the
  log had no `sessionId`. Versions before Copilot and Codex transcripts were
  imported refused those two formats with a pointer to `setup`.
- `Cannot import <path>: <reason>`: neither the log nor its file name or
  directory holds a usable session ID, the trace store refuses the session,
  for example because it was erased, the rollout is a Codex Guardian review
  thread (`it is a Codex Guardian review thread, not an agent session`), an
  Amp export holds more than one thread or was cut short (see
  [Amp threads](#amp-threads)), or
  an `aw_session.jsonl` file has a missing, invalid or unsupported
  `session.format` header (see [The header](gh-aw.md#the-header)) or an
  invalid `session.checkpoint` (see [The checkpoint](gh-aw.md#the-checkpoint)).

With no path and no mode, `import` prints its usage lines and exits 1.

Flags that cannot work together are usage errors: `import` prints one line
to stderr, exits 2 and writes nothing. `import: --with-text needs --enrich`
is one; earlier versions exited 1 for it.

Exit codes of `import`, other than `--entire` (see [Entire checkpoints](#entire-checkpoints)):

| Code | Meaning |
|---|---|
| `0` | The session was imported or enriched, or was already imported; `--discover` listed a session; or `--grade-firewall` printed a report |
| `1` | No path and no mode, or `--enrich` with no path; a log that is missing, cannot be read, imported or enriched; `--discover` found no session; or `--grade-firewall` input that cannot be read or is invalid |
| `2` | Flags that cannot work together: `--with-text` without `--enrich`; `--discover` with a path, `--enrich` or `--with-text`; `--claude-action` with a path or another mode; `--commits` without `--entire`; `--format` without `--grade-firewall`, or `--grade-firewall` with no path or another mode. Also a flag `import` does not know |

For an `aw_session.jsonl` file, the summary also prints whether its
checkpoint verified (`Checkpoint verified: sha256 a3632efd898f…, 721
records`, or `No session.checkpoint: the file's integrity is not verified`),
how many events had no recorded time (`timing: inferred`), the records it did
not import, by type, for example `Skipped 3 records not imported:
engine.heartbeat 1, firewall.token_usage (repeated requestId) 1, otel.span 1`,
and the run's gh-aw grader results and safe outputs (see
[Grades and run outcome](gh-aw.md#grades-and-run-outcome)).

Claude Code writes one log line per content block of a model response and
repeats the response's token usage on each. The import keeps that usage once,
on the response's last line, so token totals, request counts and
[`cost`](#cost) count each response once. Sessions imported by earlier versions
count the usage once per line; delete the session's directory and import the
log again to correct their totals.

Each response's `assistant_response` event stores the recorded `model`, the
transcript `message.id` as `message_id`, `stop_reason` when the line has one,
and its token usage. [`cost`](#cost) prices the session from that usage, and
`export --format otlp` and `otlp-genai` turn each response with usage into a
`chat {model}` span with its model, token counts, stop reason and message ID,
except a `<synthetic>` API error message, which sent no request.
The span's start is inferred, not recorded. See
[Model responses imported from a transcript](production.md#model-responses-imported-from-a-transcript).
Sessions imported by earlier versions have no `message_id` or `stop_reason`;
import the log again to add them.

Each `tool_use` block becomes a `tool_call` event that stores the block's ID
as `tool_use_id` (and as `request_id`). Each `tool_result` block becomes a
`tool_result` event linked to the earlier call with that ID in the same
conversation stream, with the call's `tool_name`, the time between the two
lines as `duration_ms`, and the result text as `result`; a sidechain's result
never links to a call of another stream. `export --format otlp` and
`otlp-genai` then show the call and its result as one tool span with the
`toolu_...` ID as `gen_ai.tool.call.id`, and a result marked `is_error` as a
failed one. A result with no earlier call of its ID stays unpaired. See
[Tool results imported from a transcript](production.md#tool-results-imported-from-a-transcript).
Sessions imported by earlier versions show each call and its result as two
spans; delete the session's directory and import the log again to pair them.

#### Copilot and Codex transcripts

GitHub Copilot CLI and the Copilot app write each session to
`<COPILOT_HOME>/session-state/<id>/events.jsonl`. Codex writes each thread to
`<CODEX_HOME>/sessions/YYYY/MM/DD/rollout-*.jsonl`. Neither format is
documented, so every field is read defensively: a record or field of an
unexpected shape is skipped and counted, never trusted.

The session ID is the first 16 characters of the agent's own session ID, the
ID its hooks use: Copilot's `sessionId`, else the `session-state` directory
name, and the Codex thread `id`, else the UUID in the file name. The full ID
is stored as the session's `conversation_id`. A session the hooks already
captured is therefore never duplicated: `import` prints `Session <id> is
already imported; nothing written.` and, for a Copilot file, the
`import --enrich` command that adds what the hooks missed.

What is imported:

- Prompts become `user_prompt` events and assistant text becomes
  `assistant_response` events with `text` and `model`. Copilot messages that
  are not typed prompts (skill, agent, system and autopilot messages) are
  skipped. Codex prompts and replies are each read from one record kind, so
  no text is stored twice. Reasoning, encrypted content, Codex base
  instructions and the context Codex injects as user and developer messages
  are never stored.
- Tool calls become `tool_call` events with `tool_use_id`, paired by call ID
  with a `tool_result` or, when the tool failed, an `error`. A Codex shell
  output that reports a non-zero exit code, or a custom tool output that
  starts with `Script failed`, is an `error`; `exit_code` is stored when the
  log records it.
- Each Copilot `session.usage_record` and each Codex `token_usage_record` (or,
  in a rollout without one, each `token_count` whose total changed) becomes an
  `assistant_response` with `model`, `provider`, `message_id` and `usage`, so
  [`cost`](#cost) and the exports count the session's tokens. As for Codex
  hook sessions, no request event is recorded and `llm_requests` stays 0.
- Copilot `subagent.started`, `subagent.completed` and `subagent.failed`
  become `subagent_start` and `subagent_stop`. The subagent's own records stay
  in the session with `agent_id`, `agent_type`, `is_sidechain` and
  `context_stream` `sidechain:<id>`.
- A Copilot `session.error` becomes an `error` event and a `session.resume` a
  `session_start` with source `resume`.
- A forked Codex thread's copy of its parent's history is skipped.

Text is cut to 2,000 characters and goes through the same secret redaction as
hook capture, on unless `AGENT_TRACE_NO_REDACT=1`. Each `session_start`
records `redaction` as `on` or `off`, so [`health`](#health) reports the mode.
A record with no usable time takes the time of the record before it. A record
timed earlier than the one before it keeps its place in file order: its own
time is stored as `source_timestamp`. Besides the usual counts, the summary
prints the number of model calls with token usage, how many events were
recorded out of time order, and the records not imported, by kind, for
example `Skipped 4 records not imported: hook.start 2, session.info 1,
user.message (not a prompt) 1`.

#### Enriching a Copilot hook session

Copilot hook payloads carry no response text, model or token usage, and a
tool denied at the permission prompt leaves its `tool_call` without an
outcome (see the [capture matrix](capture-matrix.md#github-copilot-cli)).
`agent-strace import --enrich <events.jsonl>` adds them to the session the
hooks captured, from that session's own transcript:

- an `assistant_response` with token usage for each model call;
- an outcome for each tool call the hooks left without one, such as a denied
  tool, with empty result or error text unless `--with-text` is given;
- with `--with-text`, the assistant response text and outcome text.
  **`--with-text` is content-bearing**: it stores the model's replies, which
  can quote prompts, files and command output.

Each is added once, however often enrichment runs. Only the main agent's
records are read, because Copilot subagents run under their own hook
sessions. Added events have a `source_type` that ends in ` (enrichment)`.
When the session has already ended, they are written between a
`session_start` (source `resume`, mode `transcript-enrichment`) and a
`session_end` that names the transcript in `source` (`[OMITTED]` when only
metadata is added). The session's `total_tokens` and `errors` are updated.

Enrichment never stores content less redacted than the session already holds:

- A session captured with `hook --metadata-only` gets metadata only: models,
  token counts and message IDs. `--with-text` adds no text and says so.
- A session whose `session_start` recorded redaction `on`, or whose metadata
  says it was redacted, is redacted again, whatever the environment says now.
- A session whose start does not record a redaction mode gets metadata only,
  with a note.

`--enrich` exits 1 with `Cannot enrich from <path>: <reason>` when the file
is not a Copilot `events.jsonl` (a Codex rollout is refused: Codex hooks
already record response text and token usage) or when the store has no
session with its ID (`import it without --enrich`). It prints `Enriched
session <id>: added <n> events` and any notes.

To enrich every Copilot hook session as it ends, set `AGENT_STRACE_ENRICH=1`
in the environment the Copilot hooks run in. `AGENT_STRACE_ENRICH=text` also
adds response text and is **content-bearing**, as `--with-text` is. The
`sessionEnd` hook finds the transcript through the `transcriptPath` that
`agentStop` recorded, else at
`session-state/<sessionId>/events.jsonl` under `$COPILOT_HOME` (default
`~/.copilot`). It reads at most
64 MB for at most 3 seconds, well inside the hook's 10 second timeout. When
the file is larger or slower, or enrichment fails for any other reason, it
adds nothing, prints one `agent-strace: enrichment skipped: <reason>` line to
stderr and the hook still succeeds. With `AGENT_STRACE_ENDPOINT` set, the
events are in the collector, not the local store, so enrichment is skipped.

#### Amp threads

```bash
amp threads export T-... > thread.json
agent-strace import thread.json
```

Builds a session from a whole [Amp](amp.md) thread, for one that ran without the
plugin. A thread that the plugin recorded is already in the store, and nothing is
written. Prompts a person sent, assistant text, token usage, tool
calls and their results are kept under the full thread ID, with the exit codes Amp recorded for
`shell_command` and `mac_shell`. Tool names and arguments are Amp's own.
Text is cut to 2,000 characters and redacted as for
[Copilot and Codex transcripts](#copilot-and-codex-transcripts). The
`session_start` records the path of the export, `redaction`, the working
directory from the thread's `file:` URI (left out when it names another host),
the Amp client version and the thread's model.

```
$ agent-strace import thread.json
Imported session T-00000000-0000-0000-0000-000000000000
  11 tool calls, 1025810 tokens
  47 events
  13 model calls with recorded token usage
  Skipped 4 records not imported: thinking 3, subagent (its steps are not in the export) 1
  Replay with: agent-strace replay T-00000000-0000-0000-0000-000000000000
```

Reasoning and the text Amp injects are never stored. Messages another thread, a
schedule or an event sent are counted and not stored, so `review` does not take
them for human turns. The export has no steps for a `Task` subagent and no
results for calls made inside `code_exec`; the summary counts both. A command
that went on in the background, or timed out on a Mac, has no exit code, and
`review` reports its outcome as unknown. So it does for one still running, or
waiting for approval, when the thread was exported. A file holds one thread.
A file with more than one thread is refused with `Cannot import <path>: the
file holds more than one Amp thread; export each to its own file`, and an
export cut short with `Cannot import <path>: not one whole Amp thread export:
<reason>`. Both exit 1 and write nothing.
[`health`](#health) grades the session `partial` at best, also after hooks add
to it: see [Amp thread export](capture-matrix.md#amp-thread-export).

#### Claude Code GitHub Action runs

`anthropics/claude-code-action` writes every message of a run to
`$RUNNER_TEMP/claude-execution-output.json` and names that file in its
`execution_file` output. The file is one pretty-printed JSON array, not JSON
Lines. `agent-strace import --claude-action <file>` imports it, and a plain
`agent-strace import <file>` does too when the file has that shape. The
[GitHub Action](review.md#github-action) imports it with the
`import-claude-action` input; see [Agents that run in CI](ci-agents.md) for
the workflow.

| Flag | Description |
|---|---|
| `--claude-action FILE` | Import this execution file. Unlike a plain path, a file of another format is refused (exit 1), not read as a JSONL log: `Cannot import <path>: not a JSON execution file (JSONDecodeError)` when it is not one JSON document, such as a JSONL log, and `Cannot import <path>: not a Claude Code Action execution file, ...` when it is JSON of another shape. Cannot be combined with a path, `--discover`, `--enrich`, `--with-text`, `--entire` or `--commits` (exit 2). |

The session ID is the `session_id` of the run's `system`/`init` message, the
same ID the run's own Claude Code transcript uses, so a run imported from
both is not duplicated: the second import prints `Session <id> is already
imported; nothing written.` When the `init` message has no usable ID, the
session is named `claude-action-` and the first 16 hex characters of the
file's SHA-256. The session's working directory is the `init` message's
`cwd`, which lets [`review`](#review) link the session to a pull request by
the files it wrote.

What is imported:

- The `init` message: working directory, model, Claude Code version,
  permission mode, tool names and MCP server status, on the `session_start`
  event (mode `claude-action-import`).
- Tool calls and results, paired by tool use ID. A subagent's messages (with
  a `parent_tool_use_id`) form their own `sidechain:<id>` stream.
- Assistant text and token usage, as `assistant_response` events. The usage
  each response repeats across its messages is counted once.
- An assistant message with an `error`, as an `error` event.
- The `result` message, on the `session_end` event: `status` (`completed` for
  a `success` without `is_error`, else `error`), `result_subtype`,
  `num_turns`, the cost the Action reported as `reported_cost_usd`, the
  number of permission denials and the denied tools, and up to 20 errors.

The Action does not put the prompt in the file, so the session usually has
no `user_prompt` event and [`review`](#review) rates its rationale
`inconclusive`. `system` messages
other than `init`, such as SessionStart hook output, are counted, not
stored. When the run stopped before Claude Code finished, the file has no
`result` message: the session ends with `status: error` and `result:
missing`, and the summary says `No result message: the run stopped before
Claude Code finished`. The Action writes no file at all when its job is
cancelled or times out.

Only assistant messages may carry a time. Other events take the latest time
before them and `timing: inferred`, and a time earlier than one before it is
replaced by that time and marked the same way. With no time in the file,
every event has the timestamp `0.0` and `timing: untimed`. Tool results
never carry a time, so they have no duration. Text is cut to
2,000 characters and redacted as hook capture is. The summary prints, as for
an `aw_session.jsonl` file, how many events have no recorded time and the
records not imported, for example `Skipped 1 records not imported:
system/hook_response 1`.

[`health`](#health) reads the session as provider `claude-code-action`
(source `action_output_import`) and grades it `partial` at best: see
[Sessions imported from a Claude Code Action run](evidence-health.md#sessions-imported-from-a-claude-code-action-run).

#### Entire checkpoints

`agent-strace import --entire [CHECKPOINT_ID ...] [--commits RANGE]` imports
the sessions recorded in Entire checkpoints into the trace store. It reads
them from this clone with git alone, from refs under
`refs/entire/checkpoints/` or the `entire/checkpoints/v1` branch: nothing is
fetched and no Entire account is needed. It is the reader that
[`review --entire`](#entire-checkpoints-in-review) uses, so what is read, what
is never read (`full.jsonl`) and how text is redacted and scrubbed are the
same; see [Sessions read from a checkpoint](evidence-health.md#sessions-read-from-a-checkpoint).

| Flag | Description |
|---|---|
| `--entire [CHECKPOINT_ID ...]` | Import the sessions of these checkpoints, and of those that `--commits` names. Cannot be combined with a path, `--discover`, `--enrich` or `--with-text`. |
| `--commits RANGE` | With `--entire`, also import the checkpoints that `Entire-Checkpoint` trailers in this git revision range name, such as `origin/main..HEAD` |

Each Entire session becomes one agent-trace session, named as the agent-strace
hooks and transcript imports name it: the first 16 characters of the agent's
own session ID. A session that spans several checkpoints is joined into one.
A session whose checkpoint records no usable agent session ID is named
`entire-` and a name made from the ID it records, or
`entire-<checkpoint ID>-<index>` when it records none.

A session already in the trace store is not imported again, whether the hooks
captured it, it was imported from the agent's transcript, or an earlier
`import --entire` wrote it. That includes a Claude Code JSONL import, which
names the session by the agent's full session ID. It is left as it is, and
one line goes to stderr:
`Skipped session <id> from checkpoint <checkpoint ID>: already in the store
(captured by hooks or imported before); nothing written`. Each imported
session prints `Imported session <id> (<agent>, <n> events) from checkpoint
<checkpoint ID>`.

A session that `tenant delete` erased, under its 16-character ID or the
agent's full session ID, is not written again; stderr names it with
`import: cannot import session <id> from checkpoint <checkpoint ID>: session
<id> was erased and cannot be recreated`. The agent's full session ID counts
for this check and the one above even when it holds a path or a secret, which
keeps it out of the imported session's metadata. Each session is written whole
or not at all: its events first, then its `meta.json`, under one store lock. If
a write fails, such as on a full disk, the import removes only what it wrote,
so the next import writes the session. An import killed before it writes
`meta.json` leaves a `.publish.json` marker in the session directory, and the
next import replaces the events it wrote. Otherwise a session directory that
holds events but no `meta.json`, such as one a hook wrote to before the
session's metadata or after the kill, counts as already in the store: it is
skipped and left as it is.

[`share`](#share), [`cognitive-debt`](#cognitive-debt) and [`health`](#health)
then work on the imported sessions, as [`review`](#review) does by session ID.
`health` grades them `partial` at best, with the reason `provider_blind_spot`:
see [Sessions read from a checkpoint](evidence-health.md#sessions-read-from-a-checkpoint).
A `share` packet labels them `Entire checkpoint` and names the checkpoint and
commits; see [`share`](#share).

A checkpoint not in the clone is named on stderr with the command to fetch
pushed checkpoints:
`git fetch origin 'refs/entire/checkpoints/*:refs/entire/checkpoints/*'`.
A checkpoint that cannot be read, such as one whose `metadata.json` is not a
JSON object, that holds a file over 64 MiB or more than 64 session
directories, is skipped and named on stderr with the reason; the other
checkpoints are still imported. One import reads at most 512 MiB from
checkpoints in total; checkpoints past that are skipped the same way.

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Every session read was imported or skipped as already in the store |
| `1` | No session was read, because every checkpoint was missing, unreadable or held no agent session; the trace store could not be read, such as when `--trace-dir` is a file; or a session could not be written to the store, such as one that was erased |
| `2` | No checkpoint ID or range, an invalid checkpoint ID, a path, `--discover`, `--enrich` or `--with-text` with `--entire`, `--commits` without `--entire`, or a `--commits` value that is empty or not a revision range, that git cannot read or that has more than 500 commits |

### `login`
```
agent-strace login --endpoint URL [--machine-name NAME] [--yes]
                   [--key-stdin] [--allow-insecure-http]
agent-strace login --status
```
Sign this machine in to a collector and save its key in
`~/.agent-strace/push.json`. [`push`](#push) uses this key for manual uploads
and, if you opt in, automatic uploads of new hook sessions. Live hook
streaming uses separate settings, `AGENT_STRACE_ENDPOINT` and
`AGENT_STRACE_AUTH_KEY`. Supply `--endpoint` except with `--status`.

Copy the sign-in command from your dashboard or ask your collector administrator
for the URL to use in `agent-strace login --endpoint COLLECTOR_URL`. If you omit
the endpoint when signing in, `login` exits with code 2 without sending a
request, even if you have a saved key.

HTTP 403 during sign-in means the collector refused the request. If GitHub
sign-in is invite-only, use the invited GitHub account.

`login` gets the key from the collector's
[sign-in](collector-contract.md#sign-in):

1. It shows the machine name, then sends `POST /auth/device` with it. It
   shows the page and the code the collector answers, and the page with the
   code filled in when the collector sends one. The collector chooses the
   sign-in service. The CLI does not open a browser.
2. It polls `POST /auth/token`. It waits `interval` seconds before the first
   poll and between polls, and adds 5 seconds after each `slow_down`. After a
   timeout, a refused or dropped connection, or a 429, 500, 502, 503 or 504,
   it doubles the wait, or waits `retry_after` when that is longer, and says
   how long it waits. The next `authorization_pending` or `slow_down` brings
   back `interval`. It stops before a wait that would end after the code
   expires.
3. It stops when the code expires, when the user denies it on the
   collector's page, on any other error, or on Ctrl-C. When the code runs
   out, or the collector answers `expired_token`, what `login` says depends
   on the polls before it:

    - **May have spent the code:** a poll that timed out or lost its
      connection after it was sent, or got a 500, 502, 503 or 504. The
      collector can give the key for an approval and its answer still be
      lost.
    - **Cannot have spent it:** a poll that never reached the collector,
      such as one whose connection was refused, or that got a 429.
    - **What `login` says:** after a poll that may have spent the code, and
      before the next `authorization_pending` or `slow_down`, that the
      sign-in may have been approved and its answer lost. After such a poll
      and a later pending answer, `the code expired or was already used`,
      since a poll that timed out can still be served after it. Without such
      a poll, `the code expired or was already used` for `expired_token`, and
      `the code expired before it was approved` when the code runs out.

A collector that answers `POST /auth/device` with 401, 404, 405 or 501 does
not offer sign-in. `agent-strace server` has none: it answers 401 when it has
a key and 404 when it has none. `login` then asks for a key, such as one from
`agent-strace server keygen`, and reads it without echo. After a 404, 405 or
501 it shows the status and says to give a key if the collector needs one,
since `agent-strace server` without a key accepts any key. `--key-stdin`
reads the key from standard input instead and skips sign-in. A key is never
taken as a flag value, which would leave it in the shell history. A typed or
piped key is 16 to 4096 printable ASCII characters without spaces: `push`
does not send a shorter one, so `login` does not save one, and says to get a
longer key from the collector. A key from sign-in shorter than 16 characters
stops `login` the same way: it saves nothing, and says the collector may
have made a key.

`login` then checks the key once with `GET /sessions`, and stops with the
collector's answer if it is not `200`. These are the only requests to the
collector. With an explicit endpoint, the CLI may also check for updates
and send product telemetry, depending on your settings.
For an `http` endpoint it uses no proxy, so `http_proxy` cannot send the key
to another host in clear text. For `https` it uses the proxy settings, as the
hooks do.

Text from the collector, such as an error message, is shown on one line
without control characters and cut to 200 characters. The key, the
`device_code` and any text in the shape of a key are shown as `[redacted]`.

After the check, `login` shows a short notice of what [`push`](#push) sends,
naming each data field that goes as recorded. `push.json` keeps no copy or
version of it, so a saved login is not asked again when a later version
changes the notice; `push --dry-run --show` prints what would be sent. Then
`login` lists the projects of
the trace store (`--trace-dir`, see [Global options](#global-options)) that
have a session started in the last 30 days, all on, and asks which to turn
off. A session with no usable start time is listed too. A project is the
working directory a session recorded; a session that recorded none belongs
to the directory that holds the store. A project turned off at an earlier
login starts off, and typing its number turns it back on. Enter keeps the
list as shown.

The interactive prompt then offers automatic uploads for new hook sessions
in all projects except those turned off. Only `y` or `yes`, in any case, enables them.
Enter, `--yes`, `--key-stdin` and noninteractive login leave them off.
If you signed in from home and saw no projects, your key still works.
Run `agent-strace push on --all` to opt in later, or
`agent-strace push --discover DIR` to review previous recordings. Neither
requires a second sign-in.

`login` writes the key and the project choices together at the end, so when
it stops early, nothing is saved. When sign-in made a key that `login` did
not save, `login` says so: the key works at the collector until it is revoked
there, unless the key check refused it. When the collector's key answer
cannot be used, one over 64 KiB included, or a poll the collector may have
served got no answer `login` could read (as in step 3, a bad status line, a
500, 502, 503 or 504 over 64 KiB, or Ctrl-C while a poll is in flight, after
its connection opened), `login` says the collector may have made a key,
whatever stops it then, Ctrl-C included, unless the user denied the sign-in.

This machine has one key. When `push.json` already has one, or cannot be
read, `login` asks before it replaces it, before it sends any request;
`--yes` replaces it at once. `login` holds a lock on `push.json` from before
its first request until it has written the file, and `logout` while it
changes the file. Another `login` or `logout` waits 2 seconds for the lock,
then stops.

`login --status` says whether this machine has a saved key. It names the
file, the collector when the saved endpoint is one `login` would take with
`--endpoint`, without a trailing `/` as `login` saves it, and the `key_id`
when it is 1 to 128 characters from `A-Z a-z 0-9 . _ -`, the
[contract's](collector-contract.md#sign-in) rule, and holds neither the key
nor other text in the shape of a key:

```
Logged in: this machine has the key key-4f1a9c for https://collector.example.com in /home/dev/.agent-strace/push.json.
```

When automatic uploads are on, it adds `Automatic uploads are on. Run
agent-strace push off --all to stop them.` Without a saved key it prints
`Not logged in: this machine has no saved key.`
It never prints the key, sends no request, takes no lock and creates nothing.
A saved key shorter than 16 characters, which an older `login` saved but
`push` does not send, gets a second line: `The key is shorter than 16
characters, which push does not send; get a longer key from the collector,
then run agent-strace login again.`
`logout` names the endpoint and `key_id` by the same rules, and the question
about a saved key names the endpoint by them.

A saved key is a `key` that is a string and not empty. For any other `key`,
such as `""`, `0`, `true`, `null`, a list or an object, `login --status`
says the machine is not logged in, and that `logout` removes the key:

```
Not logged in: the key in /home/dev/.agent-strace/push.json is not usable.
Run agent-strace logout to remove it.
```

`logout` removes such a key as it removes a usable one, keeping the project
choices, and says `It was not a usable key, so there is nothing to revoke.`
`login` replaces it without asking.

`login`, `logout` and `login --status` replace the deprecated labs
[`auth login`, `auth logout` and `auth status`](#auth). `login` does not read
`auth.json`, and does not move its tokens to `push.json`.

| Flag | Default | Description |
|---|---|---|
| `--endpoint URL` | none | Collector base URL, at most 2048 characters without a trailing `/`. Required, except with `--status`. Plain HTTP is allowed only for loopback, unless `--allow-insecure-http` is given. The URL must be ASCII, with an international host name in its `xn--` form |
| `--machine-name NAME` | the host name, cleaned | Name of this machine's key: 1 to 64 characters from `A-Z a-z 0-9 . _ -`. Sent with `POST /auth/device`, and saved. With `--key-stdin` nothing is sent, and the name is only saved. A name with any other character, such as a control or bidi character, is refused before any request. The default is the host name with each run of other characters replaced by `-`, without a leading or trailing `-` or `.`, and cut to 64 characters, or `machine` when nothing is left |
| `--yes` | off | Replace a saved key without asking, and keep the project list as shown |
| `--key-stdin` | off | Read the key from the first line of standard input instead of signing in. Refused when standard input is a terminal. The question about a saved key and the projects question, when `login` asks them, read the lines after it |
| `--allow-insecure-http` | off | Allow plain HTTP to a collector that is not on loopback. The key then crosses the network unencrypted |
| `--status` | off | Say whether this machine has a saved key, with its collector and `key_id`, then exit. Changes nothing, and takes no other option |

| Exit code | Meaning |
|---|---|
| `0` | The key and the project choices are saved, also when Ctrl-C came after `push.json` was written, which `login` then says. With `--status`: the status was shown, logged in or not |
| `1` | Nothing was saved, for example because the saved key was kept, the code expired or was denied, the collector refused the key or could not be reached, or `push.json` was locked, a symlink or not a regular file. With `--status`: `~/.agent-strace` or `push.json` cannot be read, or is a symlink or not a regular file |
| `2` | `--endpoint` is missing or invalid, `--machine-name` is invalid, `--key-stdin` found a terminal or no usable key, or `--status` came with another option |
| `130` | Stopped with Ctrl-C before `push.json` was written; nothing was saved |

#### `push.json`

```json
{
  "version": 1,
  "endpoint": "https://collector.example.com",
  "key": "ast_5c0f8e1d2b3a49768f0e1d2c3b4a5968",
  "key_id": "key-4f1a9c",
  "machine_name": "work-laptop",
  "saved_at": 1798372800,
  "projects": {
    "/home/dev/src/app": {"upload": true},
    "/home/dev/src/client-work": {"upload": false}
  }
}
```

| Field | Meaning |
|---|---|
| `version` | `1`, the version of this format |
| `endpoint` | The collector base URL from `--endpoint`, without a trailing `/` |
| `key` | The key, sent as `Authorization: Bearer <key>` |
| `key_id` | The key's ID in the collector's list of keys. Only for a key from sign-in |
| `machine_name` | The machine name |
| `saved_at` | When `login` saved the file, in Unix seconds |
| `projects` | Each project directory with a saved choice. `upload` is `false` for a project turned off, `true` for one turned on |

The optional `auto_push` records consent for new hook sessions. The optional
`project_stores` records reviewed projects for manual `push --all`. A new
login keeps project choices but requires a fresh review and a fresh opt-in.

[push-files.md](push-files.md) has this format for other clients, with how
`push` reads it.

The file has mode `0600`, in a `~/.agent-strace` directory with mode `0700`;
an existing directory that gives its group or others any access is set to `0700`. The file is
written to a temporary file with mode `0600` and renamed over `push.json`.
On Windows the file instead gets the access rules of its folder. `login`,
`logout` and `login --status` refuse a symlinked `push.json` or
`~/.agent-strace`, and a `push.json` that is not a regular file, such as a
FIFO or a directory. JSON nested too deep to parse counts as a `push.json`
that cannot be read. None of them prints the key, and nothing writes it to a
log or a trace.

### `logout`
```
agent-strace logout
```
Remove this machine's key from `~/.agent-strace/push.json`. `logout` keeps
`projects`, so a later `login` starts with the same choices, and removes the
file when there are none. It drops `auto_push` and `project_stores`, so
automatic uploads stop and `push --all` needs a new `push --discover`. It sends no request, so the collector accepts the
key until it is revoked there. `logout` names the key's `key_id`, when
`push.json` has one that `login --status` would show, to find it in the
collector's list of keys. A `key`
that is not usable is removed the same way, and `logout` then says there is
nothing to revoke. A `push.json` that cannot be read is removed. Without a
`key` field, it leaves `push.json` as it is, prints
`Not logged in: this machine has no saved key.` and exits 0. It exits 1 when
`~/.agent-strace` cannot be read, or `push.json` is locked, a symlink or not
a regular file, or cannot be written or removed.

### `push`
```
agent-strace push [--all] [--endpoint URL] [--verification [--revision] [--github-run URL]]
                  [--dry-run [--show]]
agent-strace push --evidence-only SESSION_ID [--endpoint URL] [--dry-run [--show] [--explain]]
agent-strace push --discover DIR [--discover DIR ...] [--dry-run]
agent-strace push on [--all]
agent-strace push off [--all]
```
Upload the sessions of the trace store (`--trace-dir`, see
[Global options](#global-options)) to the collector this machine signed in
to with [`login`](#login), and confirm each one by count. `push` runs once,
when you run it.

**Sign in to your own collector and push.** Start
[`agent-strace server`](server.md) with a key from `agent-strace server keygen`,
keep the key in a file only you can read, and give it on standard input.
Then preview and push from the project's directory:

```bash
agent-strace login --endpoint http://127.0.0.1:4317 --key-stdin --yes < key.txt
agent-strace push --dry-run
agent-strace push
```

```
The collector accepted the key.
...
Projects with sessions from the last 30 days in .agent-traces:
  1. on   /tmp/demo/app (1 session)
Kept the list as shown (--yes).
Saved this machine's key for http://127.0.0.1:4317 in /home/dev/.agent-strace/push.json.
Automatic uploads are off. Run agent-strace push on --all to enable them without signing in again.
Dry run: nothing was sent.
Endpoint: http://127.0.0.1:4317 (from push.json)
Tier: metadata. --show prints each body and line as it would be sent.
Would send 1 session, 7 event lines, 3390 bytes in all:
  11111111-2222-33  /tmp/demo/app  7 lines, seq 1-7, 3390 bytes
Values left out or replaced, by field (count of values):
  ...
Pushing to http://127.0.0.1:4317 (metadata tier).
  11111111-2222-33  uploaded: 7 events confirmed (7 sent in this run)
Done: 1 uploaded, 0 up to date, 0 not uploaded.
```

A second `push` sends nothing and prints `Done: 0 uploaded, 1 up to date, 0 not uploaded.`
In a directory with no trace store, `push` prints `No sessions in
.agent-traces; nothing to push.` with a pointer to `push --discover DIR`, and
exits 0.

**Send a check summary without events.** Choose a single recording by
its full local ID. Previewing works offline without a saved key. A preview
that an upload would refuse, as one without a saved key, also prints
`An upload would stop:` and why, and still exits 0. `AGENT_STRACE_PUSH=0`,
`push.enabled: false` in the current directory and, where the upload would
read it, a recorded project's config that cannot be read or names another
collector stop the preview with the upload's error and exit code.

```bash
agent-strace push --evidence-only SESSION_ID --dry-run --show
```

The preview shows one [standalone report](collector-contract.md#standalone-check-reports).
Check the failure count, comparable retries and any overlapping or later edits.
For example, one failed check and one comparable pass with `later_edits: 1`
means someone should check what changed and whether a fresh run is needed.
If no outcome was recorded, look at the original locally. No report can
reconstruct information that was never captured.

**Find the lines to review locally.** Add `--explain` to see which checks need another look.

```bash
agent-strace push --evidence-only SESSION_ID --dry-run --explain
```

For each reason, the terminal shows up to three recent line numbers in
the session's local `events.ndjson`, counting from 1 and including blank
lines. If a reason has more than three matches, the total is shown
alongside the examples. A missing or ambiguous reply points to the call. Check whether the
tool finished before retrying it. An outstanding failure points to a result
with no matching passing retry. A stale pass points to the passing result
even when it matched a failure. A write overlapped or followed that check,
so rerun it on the final revision. Even a pass with no visible edits
may lack clean snapshots. If the recording supports it, the local explanation
distinguishes uncommitted changes, a revision change during the check,
missing snapshots and snapshots that could not be read. See
[code state around checks](setup.md#code-state-around-checks) before enabling
capture. These details stay local. Check the tested revision and verify
approval separately.

The guidance goes to stderr. Keep it local, especially if your shell logs
stderr. It contains fixed messages and line numbers only. Add `--show` to
see the same JSON preview on stdout. The explanation never goes into the
report. The command refuses `--explain` without both `--dry-run` and
`--evidence-only` and sends no telemetry or network requests.

To submit, first confirm that the collector supports `POST /evidence`;
[`agent-strace server`](server.md) does. Use a signed-in machine and a
project already allowed for upload. The upload is refused while automatic
metadata uploads are on: stop them with `agent-strace push off --all`.
Check any separately configured live streaming or exports as well. Then run
`agent-strace push --evidence-only SESSION_ID`. Keep the returned case code
with the local recording if you need to revisit it.

This option is manual. It cannot be combined with `--all`, discovery,
`on`, `off`, `--verification`, `--revision` or `--github-run`. It never
queries GitHub. It processes at most 64 MiB and 50,000 events and refuses
an empty recording, an unfinished final line or conflicting tenant IDs.
A missing session end and an unverified local chain are visible in the
summary. Each invocation creates a fresh code, so the preview and a later
upload have different codes. If the recording grows, the counts can change
too. Transport retries reuse the same body. A new invocation creates a new
case. There is no automatic fallback to a session or an event upload.

The ordinary push ledger is unchanged. A later `push` without this flag
can still upload metadata for this session. See [privacy limits](security.md#standalone-reports).

**Optional metadata facts.** To see which calls look like tests and which
replies were cut, choose either or both facts in the environment of the
process doing the projection. Preview locally before sending anything.

```bash
AGENT_STRACE_METADATA_FACTS=tests,truncation agent-strace push --dry-run --show
```

- `tests` adds `data.is_test: true` on recognized shell tool calls, for
  example `go test` or `/path/to/pytest`. It does not say the command ran or passed.
- `truncation` adds `data.output_truncated: true` on a tool result with
  the hook's cut suffix and a recorded original character count larger
  than the stored preview. This can coexist with `result: "[OMITTED]"`.

An unset or empty variable adds no facts. So does a list with an empty or
unknown item, such as `tests,` or `tests,lint`: it adds neither fact. An
absent flag means unknown. Existing fields follow the normal metadata rules.
`--show` prints the actual outgoing metadata, which can include identifiers.
Keep that preview private. To apply the same choice on a subsequent push,
set the same variable for that invocation. A preview never saves the choice.

**Optional verification evidence.** To investigate what happened after a
test failed, preview a batch from a store that still has its commands
and replies. Keep the preview private.

```bash
agent-strace push --verification --dry-run --show
```

Look for `data.verification` on the **result**, or on the **error** line
that hooks record for a failed call. Read `outcome` with
`source` and `reply`. A zero exit code and a runner's final summary are
different observations. A conflict or missing reply leaves the outcome
unknown. When a command runs a test and a separate check, only a unique
test summary can supply evidence about that test.
Hooks cut a long reply. A failure still reads `failed` when its exit code
survives the cut, as an `exit_code` field or a first line such as Claude
Code's `Exit code 1`. A cut Codex, Gemini, Cursor, Copilot or OpenCode reply
keeps neither. For a cut result of a test, hooks also save what the runner's
final summary counted in the whole output, as [`output_counts`](#hook). With
it, a cut unittest, pytest, Jest or Vitest run can read `passed` or `failed`
from `runner_summary`. Without it, as in a trace from an earlier version, an
import, or another runner, a cut pass reads unknown, because the cut can hide
that no test ran.
A request for help, a listing, an option that skips every test or an
exit-zero option gets no object. A pytest, unittest, `go test -json`,
Cargo, Jest, Vitest, Mocha, RSpec, Deno or Bun run that reports no passing
test, because all were skipped or none matched, reads unknown. Other
runners can read passed after running no test. Where
[`review`](#review) reports the exit status, push can report nothing or
unknown. The runs are the ones [`review` reads](review.md#commands-that-count-as-tests-and-checks),
also behind a wrapper such as `timeout` or `sudo` and in the script of a
call that is one `bash -c` command, and `--evidence-only` counts the same
runs. A `bash -c` run reads `unknown` for `invocation` and `selection`, so
it earns no retry credit.

For a retry, `prior_seq` identifies the preceding call of that runner.
Check `invocation` and `selection` separately. Running `pytest -q a.py`
after `pytest a.py` changes the arguments but can retain the selection.
A different target, an unsupported selector or a later edit warrants
inspection. Literal pytest and unittest selections can be compared.
For example, `python -m unittest discover -s tests -p test_cart.py`
selects the same pattern with or without `-v`. Discovery comparisons
require a known working directory and a literal start directory and pattern.
Repeated pytest filters, globs and substitutions can leave comparisons
unknown. A directory change must guard the test run. For example,
`cd app && pytest` requires `cd` to succeed, while `cd app; pytest`
can run the tests in the original directory.

Output redirection and a following `| tail` do not change the runner's
arguments. A multiline script can identify a single runner even when its
exit code cannot establish that runner's outcome.
`invocation` is unknown when the directory the runner ran in is unknown.
The same arguments read `unknown`, not `same`, in another directory or
after other commands in the call, such as `export`, `source` or
`conda activate`. The same commands run first both times can still read
`same`. Another variable, wrapper or program in front of the arguments,
such as `python -m pytest` for `pytest`, reads `different`. Any of these
differences, or a command such as `export` or `source` even when
repeated, leaves `selection` unknown. After `eval`, `source` or `.`, as
after `cd`, each later call's directory is unknown unless that call or
its tool names an absolute one. A call between the two runs that sets a
variable, alias or function leaves both unknown, unless the tool records
a directory for each call and so starts each in a fresh shell. A shell
function in a call of its own, such as `conda activate`, goes undetected.
If a test file was edited, moved or deleted between the two runs, `selection`
reads `unknown`. A test file has a test name, such as `test_pay.py` or
`conftest.py`, or sits under a test folder such as `tests/`, read from the
session's starting folder. A shell command counts when it names the file it
changes, as `sed -i`, `cp`, `mv`, `rm` and `>` do, unless it writes a `.log`
file. A test setting in `pytest.ini`, `pyproject.toml`, `setup.cfg` or
`tox.ini`, an edit made by a script, `perl -pi`, `patch` or a `git` command,
and an edit recorded without its path go undetected.
The runner arguments alone cannot prove which tests ran on which revision.

Remove `--dry-run --show` only after reviewing what would be sent and
checking the receiver supports the [optional field](collector-contract.md#optional-verification-evidence).
This option applies to one batch, including a reviewed `--all` batch.
It does not enable hook uploads, restore omitted content or update
confirmed lines. Keep the same options on retries. This mode holds one
session in memory for pairing and skips sessions over 64 MiB or 50,000
events. The two Boolean annotations above are independent.

**Which revision did the check see?** Enable [code state around checks](setup.md#code-state-around-checks)
before recording. For a manual batch, first inspect the local evidence offline.

```bash
agent-strace push --verification --revision --dry-run --show
```

Look for `data.verification_revision` beside `data.verification` on the result or error line.
A `local` state includes the commit and tree IDs from matching clean snapshots
at the start and end of the check. Missing snapshots cannot be reconstructed
from the current checkout. [Other states](collector-contract.md#optional-revision-evidence)
explain gaps and mismatches. Git IDs can identify a project. Inspect them
before sharing. The bundled [`agent-strace server`](server.md) keeps the
object but stores both IDs as `[REDACTED:hex-token]`, because its secret
redaction treats any long hex string as a secret.

The snapshots are taken just before and just after the whole shell call.
A call that edits a file, runs the check and restores the file, such as
`sed -i s/1/2/ a.py && pytest && git checkout -- a.py`, still reports the
clean commit, although the check read other code. Files that Git ignores
are not part of the tree. A session edited with a rebuilt hash chain can
report any IDs, so treat this as what the machine recorded.

To compare with a specific GitHub Actions run, supply its run URL.

```bash
agent-strace push --verification --github-run https://github.com/OWNER/REPO/actions/runs/ID --dry-run --show
```

**This preview contacts GitHub.** `--github-run` implies `--revision` and
looks up the run once per command, even with `--all`. The lookup uses
`GITHUB_TOKEN` or, if it is unset or empty, `GH_TOKEN`, and never reads
the credentials `gh` stores. Any other URL shape, such as a job page,
exits 2 before any lookup. If the lookup fails, the batch stops before
upload. Use a run whose head and base repositories are the same. A
`matched` result includes the repository ID, run ID, attempt, event and
CI outcome. The run's latest attempt and outcome are read at lookup time,
so wait for the run to finish before uploading. The collector keeps the
first copy of each line, so a retry cannot replace a `pending` it stored.
This compares the run's repository to the session's recorded Git origin
and its head and tree to both check snapshots. A session origin this
client cannot read gives `unavailable`. A shell can switch directories.
These fields cannot identify which clone it used.
Read the CI outcome separately from the local check outcome. A workflow can
check out a merge commit or run a different suite. Verify the actual checkout,
jobs, tests, current PR head and authorization before closing a review.

Both options require `--verification` and work only on manual uploads and
previews. They leave previously confirmed lines unchanged. `push` takes
full option names only, so a prefix such as `--rev` or `--dry` is an error
rather than an opt-in.

**Which sessions.** A manual push includes existing sessions of any age
whose project has `"upload": true` in `push.json`. The project is the exact
working directory recorded for the session, or the directory holding the
store if none was recorded. Run `agent-strace push off` there to exclude it
from both manual and automatic uploads. Run `agent-strace push on` there to
enable it again after confirmation. This also allows manual pushes of its
history. Neither command changes what the hooks record locally.

**Automatic uploads.** Run `agent-strace push on --all` in a terminal and
confirm the saved collector. This covers new hook sessions across all
projects, including future ones, except directories turned off. Older
sessions stay local until a manual push. Check with
`agent-strace login --status`. Run `agent-strace push off --all` to stop automatic uploads
without changing manual choices.

Hook activity queues the session. The first hook after opt-in can start a
detached upload process immediately. The next hook at least five minutes
after the last trigger starts another upload, as does a session end or Stop
hook. A later trigger retries pending uploads. There is no idle timer,
daemon or `--watch` command. The local queue in
`~/.agent-strace/push-pending.json` contains paths and IDs and no key.
Automatic uploads require the default `.agent-traces/` in the recorded
working directory. Shared stores, an explicit `AGENT_TRACE_DIR` and
`AGENT_STRACE_WORKSPACE` require manual review. A recording with events
from a disabled hook, or a session ID reused across projects, may stay
local even after you turn uploads on. Use a new session for automatic
uploads and review the old one manually.
Set `AGENT_STRACE_PUSH=0` in the process running the hooks or `push` to
disable uploads in that environment.

**Review existing recordings across repositories.** From any directory,
name each root to search. Replace these examples with your own directories.

```bash
agent-strace push --discover ~/src --discover ~/work --dry-run
agent-strace push --discover ~/src --discover ~/work
agent-strace push --all --dry-run --show
agent-strace push --all
```

Discovery lists projects of all ages in flat `.agent-traces/` stores under
the named roots, skipping symlinks, hidden directories and common dependency
or build directories. It sends nothing. With `--dry-run` it also saves
nothing and needs no login. Otherwise use the project numbers to toggle
choices, or press Enter to keep them as shown. New projects start on and
previous exclusions start off. If several names refer to the same directory,
turning any one off keeps them all off in both discovery and login.
An accepted review replaces the previous set of stores. Cancellation or an
empty result leaves it unchanged.

Only the last command above sends data. It uses each store's own ledger
and includes only enabled projects reviewed for that store. Later sessions
in those same projects can go on the next `push --all`. Review again to
add stores or projects. If the same session ID appears in multiple reviewed
stores, `--all` skips every copy and warns. Both discovery and `--all`
require `AGENT_STRACE_WORKSPACE` to be unset.

`--all` goes one store at a time: each prints its own plan, or its own
`Done:` line, and the run stops at the first store that fails. A reviewed
store or project whose config cannot be read or names another collector
stops discovery and `--all` before any request, with exit 2. When the config
names another collector, or a collector that is not a usable URL, the error
names the store or the project and the file, and for another collector also
the collector the file names and the one this machine's key is for. A
project turned off sends nothing, so its config is not read. Nor is the
config of a store that holds only sessions of projects turned off, unless
one of their directories is gone.

**What is sent: the metadata tier.** Exactly this, and the two fields
`push` adds below:

- Of each session, for `POST /sessions`: `session_id`, `started_at`,
  `ended_at`, `agent_name`, `tool_calls`, `llm_requests`, `errors`,
  `total_tokens`, `total_duration_ms`, `parent_session_id`,
  `parent_event_id`, `depth`, `trace_id`, `parent_span_id`, `trace_flags`,
  `redacted`, `tenant_id` and `conversation_id`, as recorded, when each has
  its own type: a string for the IDs, `agent_name`, `tenant_id` and
  `trace_flags`, a whole number for the counts and `depth`, `true` or `false`
  for `redacted`, and a finite number of 0 or more for the times and the
  duration. A value of another type, NaN, an infinity or a negative number
  is left out, and so is a value of `0`, `false` or `""`. A text field goes only when
  `meta.json` holds that string as written: an object, a list, a number or
  a bool there is left out, even under `parent_session_id`, which the store
  reads as text. Event lines name the session's `tenant_id` only when the
  session body does. In
  `attribution`, `agent_provider` and `agent_version` go as recorded when
  they are strings, and every other value goes by the rule below: the working
  directory, the OS user and the git author become `[OMITTED]`, and a number
  such as a process ID goes as recorded, with NaN or an infinity as `null`.
  `command`, `inventory_digest`, `tickets`, `team`,
  `workspace_id` and fields this version does not know are left out.
- Of each event, for `POST /events`: `event_type`, `timestamp`, `event_id`,
  `parent_id`, `duration_ms` and `redacted`, the session's `session_id` and
  `tenant_id`, and `seq`. In `data`, these keys go as recorded, as with
  `hook --metadata-only`: `mode`, `provider`, `source`, `model`,
  `permission_mode`, `redaction`, `tool_name`, `tool_use_id`, `turn_id`,
  `hook_event`, `hook_event_name`, `stop_reason`, `reason`, `status`,
  `duration_ms`, `agent_id`, `agent_type`, `agent_name`, `child_session_id`,
  `child_link`, `token_usage`, `input_tokens`, `output_tokens` and
  `total_tokens`, and `opencode_shell_ref` when it is 24 lowercase hex
  digits, a digest that links an OpenCode background shell to its
  completion, with `capture: "metadata-only"` added. Of those, `source`,
  `reason`, `stop_reason` and `status` go only as a short label: up to 64
  letters, digits, `_`, `.`, `:` or `-`, such as `end_turn`, or
  `no session-start`. Other text there becomes `[OMITTED]`, so an imported
  session's transcript path stays here, and a `decision` event's `reason`,
  the words given to `log_decision`, goes as `[OMITTED]` even when it is one
  word.
  One of these keys that holds an object sends its key names, with each value
  by the rule below, and one that holds a list sends it empty, so no text
  below a kept key leaves. Every value in `read`
  and in each `hook_config` file goes by the rule below, so `read` keeps its
  numbers and the `summary` flag, and a hook settings file keeps whether an
  agent-strace hook is in it. `config_inventory` goes by it too, so its lists
  are empty and its digest is `[OMITTED]`. `read.sha256` is left out, since a hash can
  confirm a guessed file, and so is `prev_hash`, since the collector chains the
  lines it stores, and any event field this version does not know.
- The rule for every other value: a number, `true`, `false` or `null` goes as
  recorded; a string becomes `[OMITTED]`, and an empty one stays empty; an
  object keeps only its key names, each with `[OMITTED]`; a list becomes
  empty.

`push` adds `upload_tier: "metadata"` to the session, and `local_chain_ok`, the
result of [`verify`](#verify) on the full lines of `events.ndjson` as `push`
read them, when it read at least one event line and knows of no streamed
lines at the collector for the session (see below, and
[Session fields](collector-contract.md#session-fields)). `true` goes only in
a run whose counts read first found no event of the session, or no such
session: counts with events there cannot tell a line the collector lost, or
a gap in the file's `seq`, from a line the hooks streamed, and a run that
goes on from confirmed lines reads no counts first. `false` goes whenever
`push` knows of no streamed line. Leaving the field out does not clear a
value the collector stored before. Nothing in the trace
store changes: `push` reads it and writes only its own ledger.

**How.** For each session, `push`:

1. sends `POST /sessions` with the metadata, when there are lines to send;
2. sends `POST /events` with the lines after the last confirmed `seq`, in
   batches of at most 500 lines and 1 MB (1,000,000 bytes); a longer line
   goes alone. Each line carries `seq`, its line number in `events.ndjson`, so
   the collector stores it once however often it is sent;
3. sends `POST /sessions` again with the metadata, the last request that
   changes the session;
4. reads `GET /sessions/<id>`, and marks the session `uploaded` in the ledger
   only when `event_count` and `max_seq` equal the local file's.

A session starts with `GET /sessions/<id>` when it has no event lines here,
or when the ledger has confirmed no line of it and has no `streamed_count` for
it: a new session, or one whose runs all failed. A line with a `seq` is
stored once, so when the collector has more events than its `max_seq`, at
least the difference have no `seq`, as the hooks stream them. For a session
with event lines here, its bodies then leave `local_chain_ok` out (see
below). For one with none, when no event there has a `seq` (a `max_seq` of
`0`), the hooks streamed them all, and `push` posts nothing. A 404, or other
counts, lead to the steps above. Any other answer fails the session, or
stops the run, as it would for the other requests, before anything is
posted.

Before the first batch of a run, `push` reads `GET /sessions/<id>`, unless a
read first in that run already showed the counts, and stops when the
collector does not report `event_count` and `max_seq`: such a
collector predates storing each (`session_id`, `seq`) once, so a batch sent
again could be stored twice. A session that is uploaded, with no new line
and the same metadata, sends nothing. While its `events.ndjson` keeps the size
the ledger confirmed and its metadata is unchanged, `push` does not read the
file again: the hooks only append to it. `push` reads one session at a time.

Only full lines go: bytes after the last line break, such as a line a hook
is still writing, wait for the next run. A blank line keeps its number. A
session with a line that is not an event `push` can read, that names another
session, that has no usable timestamp, or whose `event_id` is missing, empty
or not a string is not sent, and `push` names the line. Nor is a session
whose `tenant_id`, as written, is one a receiver may refuse under the
[contract](collector-contract.md#bodies-and-lines-a-receiver-may-refuse):
more than 256 code points, one with a control character (category Cc), or
only white space. `push` sends nothing of such a session, so no collector
refuses it; each run names it with the reason (`not sent: ...`) and exits 1
until the file is fixed. The ledger, `push-ledger.json` in the trace store,
keeps the confirmed `seq` for each endpoint and session;
[push-files.md](push-files.md) has its format.

**Retries.**

- A 429 or 503 makes the run wait as long as `Retry-After`, or the error's
  `retry_after`, says, and never counts as a failure. Without either, the
  wait doubles from 1 s to at most 60 s, and starts again from 1 s after any
  other answer. A wait of more than 300 s, or more than 900 s of waiting in
  one run, backoff included, stops the run. Nothing is lost: the next run goes
  on from the ledger.
- A refused, dropped or timed-out connection, a cut TLS connection, or a 500,
  502 or 504, is tried
  5 times in all, waiting about 1, 2, 4 and 8 s between tries (half to all of
  each, at random). Then a collector that cannot be reached stops the run,
  and a 5xx answer fails that session only. A host name that does not
  resolve is tried the same way. Any other connection error, such as a TLS
  certificate that does not verify, stops the run at once.
- A reset or cut connection on a `POST /events` of two or more lines, or a 413,
  splits the batch in two halves and sends each at once. Python's HTTP client
  sends the whole body before it reads the answer, so a collector that
  refuses a body over its limit can look like a reset instead of a 413. A
  one-line batch that gets a reset is sent once more; a second reset, or a
  413, fails that session.
- Lines refused with `internal_error` are sent again alone, with the same
  backoff. Any other [refusal code](collector-contract.md#refusal-codes), or a
  refusal the answer does not list, fails the session: that line is not
  stored, so the counts could not match.
- A 401 stops the run: run `login` again. So do a redirect, which is not
  followed, a 404 to a `POST`, and a 405 or 501 to any request.
- A 403 (`forbidden`, "the key cannot do this") fails only that session,
  such as one a collector does not take for this key's tier, and logging in
  again would not change it. `push` names it (`not uploaded: the collector
  refused this session for this key: ...`), does not send it again in that
  run, and goes on with the next session. The ledger keeps the 403's code,
  such as `forbidden` or `quota_exceeded`. The run ends with `The collector
  answered HTTP 403 to every session in this run, so this machine's key may
  not be allowed to send to it.` only when at least one session got a 403,
  every session `push` tried to send got one, and no session was uploaded,
  up to date, streamed or settled by exact count (see below), left out (in
  a project not turned on in `push.json`, one `push` cannot read, or one the
  collector contract says a client does not send, such as one whose ID or
  `tenant_id` the contract does not accept) or held back (sent with another
  tier, or with metadata rules this version does not use).

One session that fails does not stop the others. A failed session stays
`sending` in the ledger with its error code, and the next run sends it again.

**When the collector lost a session.** `push` reads the collector's counts
only for a session it sends: one with new lines or new metadata. When the
collector then has fewer events, or a lower `max_seq`, than the local file,
the ledger forgets what it confirmed, and the next run sends the whole
session. An uploaded session that has not changed is not checked again, so a
collector that lost it gets it back only once it changes. To send every
session again, delete `push-ledger.json` in the trace store: the collector
stores each (`session_id`, `seq`) once, so nothing is stored twice.

**When the metadata rules change.** The ledger records the version of the
rules each session went with. After an upgrade that changes them, an
uploaded session with no new lines stays up to date. A session's new lines go
with the new rules: the collector keeps the first copy of each `seq`, so the
lines it has cannot be replaced. The ledger's `earlier_rules` records up to
which `seq` the earlier version went. A session sent with rules newer than
this version, or with a version it does not know, gets no new lines. The
same holds for a session the ledger says went with another tier: up to date
while it has no new lines, and then not sent.

The ledger records what `push` confirmed. Lines that a run sent but did not
confirm, because it failed or was stopped, may be stored under that run's
rules, whatever `sanitizer_version` and `earlier_rules` say.

**Endpoint.** The first of these wins: `--endpoint`, then
`AGENT_STRACE_PUSH_ENDPOINT`, then `push.endpoint` in the config file of the
current directory, then `push.json`. There is no built-in default. `push`
sends the key only to the endpoint `login` saved it for: when the first
endpoint found is another one, `push` stops before any request and names
both. So a project can set its collector, and a `push` run in its directory
never sends to another one, unless `--endpoint` or
`AGENT_STRACE_PUSH_ENDPOINT` names the endpoint, since those come first:

```yaml
# .agent-strace.yaml (or .agent-strace.yml, or "push" in .agent-strace.json)
push:
  endpoint: https://collector.example.com
```

To select the endpoint, `push` reads the config file of the directory it
runs in once per run, and only when neither `--endpoint` nor
`AGENT_STRACE_PUSH_ENDPOINT` is set. A config file there that it cannot read
stops it before any request, since it could name another collector. So does
one that is not valid JSON, or whose `push` is not an object (JSON) or a
block of `key: value` lines with the URL on the `endpoint:` line (YAML),
and a YAML file with an explicit `? key`. `push:` with nothing, `null`, `~`
or `{}` after it names no endpoint.

Discovery, `push --all` and automatic uploads also check the directory
holding the store and the recorded project. Discovery and `push --all` skip
the check for a project turned off in `push.json`. Set `push.enabled` to `false`
in the project's config to exclude it from these operations and from a manual
push run in that directory. An explicit endpoint override cannot bypass this choice or redirect uploads from a
project configured for another collector.

Use one YAML document with consistent indentation for top-level keys.
Write the settings directly under `push:` and avoid YAML merges or duplicate
keys. Ambiguous configuration can stop uploads.

`push` reads `push.json` as `login --status` does: a symlinked
`~/.agent-strace` or `push.json`, or a `push.json` that is not a regular
file, such as a FIFO or a directory, stops it at once, with exit 1, and so
does a saved endpoint that `login --endpoint` would not take, such as one
over 2048 characters.

`push` never reads `AGENT_STRACE_ENDPOINT`, which switches the hooks to live
streaming. Hooks run with `--metadata-only` stream with these rules: see
[`hook`](#hook). Without a key in `push.json`, `push` makes no collector request, and a
key shorter than 16 characters stops it the same way: `push` does not send
one, so get a longer key from the collector, then run `login` again. Text from
the collector that `push` shows is one line of at most 200 characters, with
the key and any text in a key's shape as `[redacted]`, and `push` never
prints the key. The ledger keeps a collector's error code only when it is a
[public code](collector-contract.md#codes), and otherwise `http_<status>`. It never
follows a redirect, sends `Agent-Strace-Contract: 1`, and uses no proxy for an
`http` endpoint, as `login` does.

`agent-strace server` stores the [contract session
fields](collector-contract.md#what-agent-strace-server-implements) only when it
creates a session, so it keeps `local_chain_ok` from the first upload.

**After the hooks streamed a session.** Lines the hooks stream to the same
collector with `AGENT_STRACE_ENDPOINT` have no `seq`, and a hook that streams
writes no event lines, so `push` has none of them to send or to confirm the
collector's copy by. For a session with no event lines here, `push` reads
`GET /sessions/<id>` first. When the collector has events with a `max_seq` of
`0`, `push` posts nothing: the hooks sent the session's metadata with its
lines, and `push` cannot tell whether they ran with `--metadata-only`, so it
does not post its own metadata, with `upload_tier: "metadata"`, over theirs.
It names the session (`streamed, not confirmable: the collector has 8 events
without seq, and this machine has none`) and counts it in the `Done:` line as
streamed. It is not a failure. The ledger records it as `uploaded`, with the
collector's count in `streamed_count`, so later runs send no request for it
and count it as streamed again, until the metadata `push` sends for it
changes or `events.ndjson` gains an event line. A change that adds neither
sends nothing: a blank line in `events.ndjson`, or a field `push` leaves out,
such as `command`, changing in `meta.json`. After a change that does, `push`
reads its counts once more.

While the ledger has `streamed_count` for a session, the collector holds
lines this machine never had, so `push` posts the session's metadata without
`local_chain_ok`.

**Local lines next to streamed ones.** A session can have event lines here,
from hooks run without `AGENT_STRACE_ENDPOINT`, and lines the hooks streamed
to the same collector. `push` counts the streamed lines exactly from counts
it reads before it posts anything of the session, with a `max_seq` of `0`,
for a session the collector stores with `upload_tier: "metadata"`, as a
`--metadata-only` hook sends it, while the ledger shows that no `push`
posted the session there: it has no entry for the session, or one a run
wrote after such counts, for a session with no event lines here then, and
no run has sent the session since. Before `push` posts such a session, it
writes the ledger with a `sending` entry for it, so a run that stops or is
killed after the post leaves that entry. For a session the ledger has no
entry for, the entry goes with the ledger write after the session before it
in the run. Otherwise, as for the run's first session, `push` writes it just
before the post. So a first push of sessions with event lines here writes
the ledger once for each session it can read, once more for the first of
those, and once more for each session it cannot read that comes right after
one it can. When the counts at the end of a run then
have the local file's `max_seq`, and the local lines plus exactly that many
events, `push` settles the session by exact count: the local lines
are confirmed by count, as for any session. So a local line the collector
lost at any time after `push` counted the streamed lines, in that run or
between runs, goes unseen when the hooks streamed one more line since: a
later run that settles the session again goes by the same count. It names
the session (`settled by exact count: 3 events confirmed (3 sent in this
run), next to the 2 events without seq the hooks streamed`), counts it in
the `Done:` line (`1 settled by exact count`), and exits 0. The ledger marks
it `uploaded`, with `settled: "exact_count"` and the count in
`streamed_count` and `streamed_exact` (see
[push-files.md](push-files.md#the-upload-ledger)). So later runs send nothing
for it while it is unchanged, count it as up to date, as the dry run does,
and leave `local_chain_ok` out. When it gains local lines and no streamed
ones, the run settles it again. The run that settles a session costs the
requests of any run that sends it, then 0 while it is unchanged: 5 for a
session streamed and then recorded here, with no `push` in between, since
its read first gives the count; 4 for one first pushed while it had no event
lines here, or settled before, and 5 when its batch is the run's first and
no read first in that run showed the counts (see above).

Other counts settle nothing, since a lost local line and one more streamed
line give the same count, and every run that sends such a session fails it
with `count_mismatch`. That is the case for a session the hooks streamed
lines for after `push` counted them, also while it sent the session; one
whose local lines `push` confirmed before the hooks streamed (see below);
one whose counts read first had lines with a `seq`; one the collector does
not store as the metadata tier, such as one the hooks streamed without
`--metadata-only`, whose lines may hold content; one a `push` posted before
it counted: in a run that failed, including one that failed before it
posted anything, since the ledger does not tell the two apart, in a run that
stopped or was killed once it wrote that `sending` entry, even before it read
the session's counts, or in a version of `push` that does not write
`streamed_exact`; and one the collector did
not have when `push` read it first. When the counts at the end of a run
have the local file's `max_seq` and at least `streamed_count`
more events than the file, the streamed lines explain the difference, and
the ledger sets `streamed_count` to the events beyond the file's: the count
it had, or more, when lines were streamed since or hid in the file's `seq`
gaps (see below). So later runs still leave `local_chain_ok` out, and check
for lost lines against every streamed line those counts showed. A run in
which a request fails keeps `streamed_count`, since `push` then has no
counts to go by.

The ledger gets `streamed_count` in two more ways:

- The collector has lines without `seq` for a session the ledger has
  confirmed no line of: the hooks streamed lines before this machine had
  any, with no `push` in between, or after a run whose last `GET` failed,
  or with an older `push` in between. When the counts read first show more
  events than `max_seq`, every body of that run leaves `local_chain_ok` out,
  and the ledger records the difference from that run, which a failed
  request keeps. The difference is a lower bound: a file with blank lines
  has gaps in its `seq`, and streamed lines can hide in them. Hidden lines
  are learned at the end of a run whose counts have the file's `max_seq` and
  more events than the file, at least `streamed_count` more when the ledger
  has one: the ledger then records every event beyond the file's. When every
  streamed line hides, the difference is 0 or less, so the counts read first
  find none streamed. They find events, though, so that run still leaves a
  passed `local_chain_ok` out.
- A session already uploaded gains streamed lines. `push` reads no counts
  before it sends such a session, so it cannot see them, and no run that
  goes on from confirmed lines posts a passed `local_chain_ok`. A collector
  that stores contract fields on update keeps the value it stored before.
  When that run finds the file's `max_seq` and more events than the file,
  the ledger records the difference as `streamed_count`, and later runs
  leave `local_chain_ok` out whatever the chain result.

`push` cannot tell how the hooks ran, so two cases mix the tiers:

- When the hooks' first requests for a session were lost, such as with the
  collector down when it started, the collector has no such session the
  first time `push` sends it. `push` creates it with its own metadata, with
  `upload_tier: "metadata"`, and the lines that hooks without
  `--metadata-only` stream later land in that session.
- A session that hooks without `--metadata-only` streamed, and that gains a
  local event line, gets `push`'s metadata body, with
  `upload_tier: "metadata"`, over the hooks' one: `push` posts a body for
  every session with lines to send.

For the same reason, a count can be exact for streamed lines that are not
all the metadata tier's, and `push` can settle the local lines next to
streamed lines that may hold content:

- The hooks streamed with `--metadata-only` and then without it, to the same
  session ID: the collector still stores the session as the metadata tier,
  and the counts cannot tell those lines apart.
- They streamed without it and then with it, at a receiver that sets the
  fields an update sends.
- The ledger was deleted, or replaced because `push` could not read it,
  after a `push` posted the session, or a `push` of 0.152.0, 0.153.0,
  0.154.0 or 0.155.0, which writes no entry before it posts, stopped or was
  killed after it posted a session the ledger had no entry for: with no
  entry, `push` takes the `upload_tier` that `push` posted for the hooks'
  own.

When the collector then has fewer events than `streamed_count`, plus the
lines `push` sent in that run, it lost lines the hooks streamed, or the
session was deleted there. A collector stores every line it accepts, and
deletes only whole sessions (see the [collector
contract](collector-contract.md#delete-sessions)). `push` names the session
(`not uploaded: the collector now has 2 events, fewer than the 3 streamed
events it had; this machine has no copy of the streamed lines to send
again`), and the run fails, as it does when a collector lost lines `push`
confirmed. This machine has no copy to send. The ledger keeps, as
`streamed_count`, the collector's count less the lines sent in that run, when
that is above `0`: the streamed lines the collector still has. So later runs
still leave `local_chain_ok` out and check for lost lines against that count,
and a session with no event lines here is recorded as streamed with it. With
none left, the next run goes by what the collector has then, and a session
with no event lines here is uploaded with no events. Lines the hooks streamed
in between count toward what the collector has, so a loss they make up for
goes unseen.

**`--dry-run`** prints the endpoint and where it came from, why a push would
stop if it would, the tier, each session with the lines and bytes that would
leave, the values left out or replaced by field, and the sessions left out.
When a push would leave out a session it cannot read or that the ledger holds
back, and exit 1 for it, the plan says so after those sessions, as in
`A push would leave out 1 session and exit 1.` The dry run still exits 0 for
these, and without a saved key, so the plan can be read before `login`.
`AGENT_STRACE_PUSH=0` and `push.enabled: false` in the current directory turn
uploads off: they stop the dry run before the plan, with the `Error:` line
and exit 1 of a push.
It makes no collector request, writes nothing and works without a collector
key. It takes no lock on the ledger, so it cannot tell when another `push` is
using the store. Only an explicit `--github-run` contacts GitHub. `--show` also
prints each `POST /sessions` body and `POST /events` line as it would be
sent, on your own terminal. For a session `push` would read the counts for
first, the dry run cannot know what the collector has for it, and shows the
metadata `push` posts when it has no event of the session. For one with
confirmed lines and no `streamed_count`, it shows the metadata without
`local_chain_ok` unless the chain fails, as a run that goes on from those
lines posts it.

| Flag | Default | Description |
|---|---|---|
| `--endpoint URL` | see above | The collector to push to. It must be the endpoint in `push.json`, in any spelling of it |
| `on`, `off` | none | Allow or exclude the current directory for manual and automatic uploads. With `--all`, turn automatic uploads on or off. `on` needs a saved key and asks in a terminal; `off` works before `login`. Takes no other option but `--all` |
| `--all` | off | Upload from reviewed stores. With `on` or `off`, change automatic uploads for this login instead |
| `--discover DIR` | off | Review existing projects under DIR without uploading. Repeat for more roots. Cannot combine with `--all`, `--evidence-only`, `--show`, `--verification`, `on` or `off` |
| `--dry-run` | off | Print the plan or discovered projects without saving or uploading. An explicit `--github-run` still queries GitHub |
| `--evidence-only SESSION_ID` | off | Send one standalone check summary with a fresh case code and zero event rows. Preview with `--dry-run --show` |
| `--explain` | off | With `--evidence-only SESSION_ID --dry-run`, show local review lines and next steps on stderr |
| `--verification` | off | Include client-reported check outcomes and retry comparisons on linked results in a batch or preview |
| `--revision` | off | With `--verification`, include local revision evidence and, for a clean match, commit and tree IDs |
| `--github-run URL` | off | With `--verification`, query a GitHub Actions run even during preview. Implies `--revision` |
| `--show` | off | With a manual upload dry run, also print each body and line that would be sent |

| Exit code | Meaning |
|---|---|
| `0` | Every session that can go is uploaded, up to date, streamed or settled by exact count, or the dry run printed its plan, also when it says a push would stop or leave a session out. Also: `on`, `off` or a discovery review saved its choice or found nothing to change, or `--evidence-only` uploaded its case or printed its preview |
| `1` | A session is not uploaded, or the run stopped: not logged in, another endpoint named, the key refused, the collector not reached or asking to wait too long, a requested GitHub run could not be read, another `push` running on the store, or a ledger of another version. Also `AGENT_STRACE_PUSH=0`, `push.enabled: false` in the current directory, no reviewed stores for `--all`, a `push.json` of another version, `push on` declined, outside a terminal or without a saved key, and, with `--evidence-only`, a session that cannot be read or summarized, automatic uploads on, a project not turned on, or a case the collector did not confirm. With `--dry-run`, a problem with the saved key or endpoint, such as not logged in or another endpoint named, a session left out, and, with `--evidence-only`, automatic uploads on or a project not turned on, are lines in the plan instead, with exit 0 |
| `2` | `--endpoint`, `AGENT_STRACE_PUSH_ENDPOINT` or `push.endpoint` is not a usable URL; or, with neither of the first two set, the config file in the current directory cannot be read or has a `push` that is not a block or an object; or an invalid combination of push options, or a `--github-run` value that is not a run URL; or, with `--discover` or `--all`, a reviewed store's or project's config that cannot be read or names another collector, unless the project is turned off |
| `130` | Stopped with Ctrl-C; the sessions confirmed before it are in the ledger. With `--evidence-only`, it says whether a report may have been sent: check the collector before running it again, since a new run makes a new case code |

---

<a id="understanding-sessions"></a>

## Look at a session

### `list`
```
agent-strace list [--tenant ID] [--ticket ID]
```
List all captured sessions with ID, timestamp, duration, tool calls, and errors.
`--tenant ID` performs an exact tenant match before listing metadata.
`--ticket ID` lists the sessions that name the ticket. It compares whole IDs and
ignores letter case.

To give a session its tickets, set `AGENT_STRACE_TICKET` before the agent
starts, with a comma between IDs:

```bash
export AGENT_STRACE_TICKET=PAY-1432,PAY-1440
agent-strace list --ticket PAY-1432
```

Hooks, `record` and `record-http` read the variable when a session starts and
store the IDs as `tickets` in `meta.json`. A resumed session keeps its tickets
and adds new ones. An ID can have up to 100 characters, and a session keeps its
first 20 IDs. An ID is only a join key: nothing checks that the ticket exists.

The `tickets` section of `.agent-strace.yaml` (or `.agent-strace.yml` or
`.agent-strace.json`) in the agent's working directory finds IDs without the
variable:

```yaml
tickets:
  patterns:
    - 'PAY-\d+'
    - 'REQ-\d{4}'
```

Each pattern is a Python regular expression, best written in single quotes. The
patterns are matched against the name of the git branch when a session starts or
resumes, and against its first prompt. Each ID is stored with its `source`:
`env`, `branch` or `prompt`. An ID that has more than one keeps the first of
these.

- The whole match is the ID. A match that starts or ends inside a longer word or number is skipped, so `REQ-\d{4}` finds nothing in `REQ-14320`.
- Letter case counts. For a branch such as `fix/pay-1432`, write `(?i)PAY-\d+`.
- Name your projects. `[A-Z]+-\d+` also finds `UTF-8` and `SHA-256`.
- Only the IDs are kept from the prompt, and secrets are redacted before the search. With `--metadata-only` or a remote collector (`AGENT_STRACE_ENDPOINT`), hooks search only the branch. `record` and `record-http` see no prompts.
- [`review --commits`](review.md#tickets) searches the commit subjects with the same patterns.
- A search that takes more than 5 seconds is stopped. A pattern that cannot be used, is empty or is longer than 200 characters is skipped, and only the first 20 patterns are used. Each of these prints a line on stderr.

A `meta.json` written by an older collector can hold a start time or end time
that is not a usable number, such as text, a list, an object, `true`, `null`,
NaN or a value out of range. `list`, `stats`, `replay` and `tree` show such a
value as missing, as they do for the duration of a session that has not
ended. `replay --expand-subagents` shows event times from the root session's
start. When that start is missing, it counts from the root's first event, as
`replay` does.

A start time that is not usable also reads as missing in these commands:

- `dashboard` shows `?`. `dashboard --trend --html` takes its period and annotation positions from the usable starts.
- `timeline` counts from the first event and shows that event's time as the start.
- `fingerprint` takes the period from the usable starts. With none, the period and the default ID are empty.
- `curve` counts the session, but measures the days from the usable starts.
- `sample` writes `null` as the start, and `--strategy recent` treats the session as the oldest.
- `mcp-scan` finds no session earlier than it, and does not count it as earlier than another session.
- `review` sorts the session as if it started at 0.
- `skills <id>` times the skill loads from the first event.
- `pr-comment` and `eval gate` do not use it for the duration.
- `pr-comment` and `review` never link the session by commit time. When no session has a usable start time, they link the latest session.
- `server --dashboard` takes the start from the first item on the review and share pages, and leaves `started_at` out of `/api/sessions`.

An end time that is not usable reads as no end, as `null` does:

- `postmortem` and `postmortem --list` treat the session as not ended, so a stale heartbeat reports it as crashed.
- `health` does not count the session as finished.
- `baseline check` scores it as an open session, and `baseline update` leaves it out.
- `eval gate` reports the session as `killed` when it has no `session_end` event, and does not use the end for the duration.
- `pr-comment` reports the session as in progress when it has no `session_end` event, and does not use the end for the duration.
- `server --dashboard` takes the end from the `session_end` event on the review and share pages, and leaves `ended_at` out of `/api/sessions`.

Such a session is in no time window. `dashboard --trend --since`, `drift`,
`budget-report`, `team-report`, `context-score`, `lint --all --since`,
`mcp-scan` without `--session`, `oncall`, `cost --breakdown provider`,
`cost --tenant`, `policy backtest`, `policy diff`, `policy coverage`,
`eval dataset auto`, `baseline update`, and the project budget in `watch`,
`record` and `record-http` leave it out. `skills` without a session ID counts
it as unreadable or malformed.
`config-watch affected` always leaves it out, since it cannot place the
session after a change. `share` refuses a session whose start time, or end
time when set, is not usable. See [`share`](#share). `cognitive-debt --session`
refuses such a session, as `cognitive-debt` without `--session` does.

A `meta.json` can also hold a `total_duration_ms`, `tool_calls`, `llm_requests`,
`errors`, `total_tokens` or `depth` that is not a usable number, such as text,
an object, `null`, NaN, infinity, a negative number, `true` or an integer too
large for a float. A count or a depth must also be an integer, so `2.5` and
`3.0` are not usable. A command that reads one of these fields treats such a
value as missing, and so do the `server --dashboard` pages. Each shows, writes
or sends what it does for a session without that field. For a duration, some
commands use the end time minus the start time instead. A count or a depth
reads as 0. A hook that adds to such a count starts again from 0. The
exceptions:

- `baseline update` leaves out a session whose duration, `tool_calls` or `llm_requests` holds such a value, and `baseline check` reports it as `[UNSCORED]`. A duration that is `null` or empty still counts as 0 ms. See [`baseline`](#baseline).
- `org-report` refuses a session whose duration is not usable or whose count or depth is not a non-negative integer.
- `share` refuses NaN and infinity, as it does in any `meta.json` field.
- `validate` reports a value that breaks the trace schema.
- For the `mcp` tools, see [mcp.md](mcp.md).
- `inspect`, the `server` API and other commands that copy the whole record keep the value as stored.

A `meta.json` can also hold an `agent_name`, `command`, `team`,
`parent_event_id`, `trace_id`, `parent_span_id` or `trace_flags` that is not a
string, such as `null`, a list, an object, a number, `true`, NaN or infinity.
A command that reads one of these fields as text treats such a value as
missing, and so do the `server --dashboard` pages. Each shows, writes or sends
what it does for a session without that field. An `attribution` that is not an
object reads as `{}`. Only `true` counts as `redacted`. The exceptions:

- `org-report` refuses the session.
- A `tenant_id` that is not a string does not read as missing, because that would move the session out of its tenant. `backfill-meta` does not rebuild a parent whose child session has one. The `tenant` commands and `org-report` refuse the session. So do the OTLP exports (`export --format otlp`, `otlp-genai` and `temporal`) and the `server --dashboard` OTLP download. They also refuse a `tenant_id` that is only whitespace, and a stripped `tenant_id` over 256 characters or with a control character. They export an accepted `tenant_id` stripped. See [Sessions with unusable event timestamps](#sessions-with-unusable-event-timestamps) for the line.
- `share` refuses NaN and infinity, as it does in any `meta.json` field.
- For the `mcp` tools, see [mcp.md](mcp.md).
- `inspect`, the `server` API and other commands that copy the whole record keep the value as stored.

A `meta.json` is corrupt when it is not valid JSON, is not a JSON object, or
nests objects and arrays more than 128 levels deep. `list`, `stats` and
`health` skip that session and show the rest of the store. `audit-readiness`
fails its hash chain integrity check and names the session. Commands that read
that one session by its ID, such as `inspect`, `replay`, `explain`, `export`,
`stats <id>` and `health <id>`, exit 1 with one line. So do the exports that
read every session in the store: `compliance export` without a session ID,
`export --format eu-ai-act --all`, and `export` with `--scores`, `--metrics` or
`--backend` and `--since`. The line names the session and the reason:

```
Error: session bbbb2222 has a corrupt meta.json: metadata nests more than 128 levels
```

A session ID prefix gets the same line and exit code when the corrupt session
is the only match. A prefix that also matches another session, readable or
corrupt, is refused as [ambiguous](#session-ids), with the line that names the
matches. `review` and `pr-comment` print either line after their own prefix, as
in `review: session <id> has a corrupt meta.json: <reason>`. `review` exits 2
and `pr-comment` exits 1.
`setup --verify --live --session` names either one in its own failure line and
exits 1.
`cognitive-debt` keeps `Error: trace input could not be read safely` for a
corrupt session, and prints the ambiguous prefix line as is.
`cost --tenant` skips a corrupt session, because its tenant cannot be read.
`agent-strace server` answers `GET /sessions/<prefix>` and
`GET /sessions/<prefix>/events` with 400 and the message, for a corrupt session
and for an ambiguous prefix. With `--dashboard`, the session's events and its
review, compare, share, and OTLP actions answer the same way. MCP tools return
it as an error. `verify` checks only `events.ndjson`, so it still checks a
session given by its full ID.

To read the session again, move its `meta.json` out of the session directory.
Then run `agent-strace backfill-meta --apply`, which rebuilds the metadata from
the session's events.

| Column | Counts |
|---|---|
| `Tools` | Tool calls from any capture method: hook tool calls, MCP `tools/call` through the proxy, `@trace_tool`, imported tool uses |
| `LLM` | Model requests: MCP `sampling/createMessage`, `@trace_llm_call`, imported responses with token usage. Hooks record none, so hook sessions show 0 |
| `Err` | Failed tool calls (hooks, decorator) and JSON-RPC errors (MCP proxy) |

### `replay`
```
agent-strace replay [session-id] [--format terminal|html] [--live] [--speed N]
                    [--filter TYPES] [--limit N] [--expand-subagents] [--tree]
                    [--diff SESSION_B] [-o FILE]
```

| Flag | Description |
|---|---|
| `--format html` | Export a self-contained HTML replay: the same layout as [`share`](#share), with a play button and a slider |
| `--diff SESSION_B` | Export side-by-side HTML diff against SESSION_B |
| `-o`, `--output FILE` | File for `--format html` (default: `session-<first 12 characters of the ID>.html`) or `--diff` (default: the first 8 characters of each ID, as in `diff-aaaa1111-vs-bbbb2222.html`) |
| `--live` | Pause between events for the time that passed between them, divided by `--speed`. Each pause is at most 2 seconds |
| `--speed N` | Speed multiplier for `--live` (default: `1`, the recorded pace). Use `--speed 2` for twice as fast, and `--speed 0` to print every event at once, as without `--live` |
| `--filter TYPES` | Comma-separated event types to show, such as `tool_call,error`. An unknown type prints `Invalid filter` and exits 1 |
| `--limit N` | Show only the first N events, with a line that says how many were left out |
| `--expand-subagents` | Inline subagent sessions under the parent tool_call that started them (the child's `parent_event_id`). When one tool_call started several, each shows, in start order |
| `--tree` | Show session hierarchy without full replay |

Both HTML outputs show event text and session ids as plain text.

The `--format html` page opens with every step shown. Play replays the session
from the start, revealing steps in order, and the slider jumps to any point;
the estimated cost follows the position. The page holds the full event data,
like `share --include-content`, so review it before you share it.

A shell call the agent gave a `description`, as Claude Code, Copilot CLI and
Gemini CLI do, shows `Purpose (agent-stated): <description>` under the call.
A call that only runs Entire's `echo "Entire-Session-Intent: <goal>"` shows
`Session intent (agent-stated, unverified): <goal>` instead. Both are shown
only when they are [short plain text](review.md#the-agents-stated-goal).

When stdout and stderr are both terminals and the session recorded a git
branch or commit, `replay` ends with one line on stderr that names the next
step: `Review what this session proved before you open a PR: agent-strace review <id>`.
It adds `--trace-dir` when the store is not the default one. `--diff` prints
no such line. Piped or redirected output never has it.

Codex runs subagents inside the parent session. Replay tags each of their
tool events with `[subagent <agent_type> <last 8 characters of agent_id>]`,
shows the full `agent=<agent_id>` on `subagent_start`/`subagent_stop`, and
shows what the subagent returned under `subagent_stop`. `--tree` and
`--expand-subagents` use the same tags and list each in-session subagent with
its tool count under the session.

The `--format html` cost counter is the running `agent-strace cost` estimate at
the default model, so it ends at that command's session total. For a session
`agent-strace cost` refuses, the counter shows `n/a` instead of a dollar figure.

### `explain`
```
agent-strace explain [session-id]
```
Plain-English phase breakdown: what the agent did, files touched, retries, wasted time. Each phase lists the Codex subagents that ran in it with their tool counts. When a recorded MCP call carries `arguments.telemetry.intent`, the phase shows it as `Intent (agent-stated): <tool>: <intent>`, up to 8 per phase, when the intent is [short plain text](review.md#the-agents-stated-goal). The agent wrote it, so it is what the agent said it meant to do, not something the trace proves. No LLM required. On a terminal, it ends with the same `agent-strace review <id>` line as [`replay`](#replay).

When the agent gave a `bash` call a `description`, as Claude Code and Copilot CLI do, a `Purpose (agent-stated): <description>` line follows its `Ran:` line. When the session states a goal with Entire's `echo "Entire-Session-Intent: <goal>"`, or was read from an Entire checkpoint that holds one, a `Goal (agent-stated, unverified): <goal>` line follows the `Session:` line, and the echo is not listed as a command. Both are the agent's own words and are shown only when they are [short plain text](review.md#the-agents-stated-goal).

A `Changed with no file event` line after `Files touched` lists the files that git says changed during the session and that no edit is recorded for, such as a file a Python heredoc wrote. `+7 -4` are git's line counts, and `shell redirect` means that a recorded shell command names the file as a `>` or `tee` target. The hooks record the [working tree](#recorded-working-tree) this needs when the session starts and ends.

### `blame`
```
agent-strace blame FILE:LINE [--json]
```
Find the session and the event that wrote a line of a file in a git checkout. Run it where the trace store is, or pass the global `--trace-dir`. It reads only git and the trace store, and writes nothing.

```
$ agent-strace blame src/auth.py:42

src/auth.py:42

  Commit:      3f9c1d20ab54 (src/auth.py:40)
  Confidence:  exact
  Session:     a84664242afa4516 (session wrote the file)
  Event:       #14 Edit, 2026-12-20 09:31:07 UTC
  Prompt:      Reject expired tokens in the login handler

What led to it: agent-strace why a84664242afa4516 14
```

1. `git blame` names the commit, with the file and line there. Your git settings apply, such as `blame.ignoreRevsFile`.
2. The commit is linked to sessions. When it has `Agent-Strace-Session: <session-id>` trailers, or the `Amp-Thread-ID: https://ampcode.com/threads/<thread-id>` ones Amp writes, only the first 50 sessions they name and their subagents are read. Otherwise the sessions that wrote the file while the commit was made are, as in review's [`file_overlap` link](review.md#how-sessions-are-linked): from 24 hours before the commit to an hour after it. Of the sessions that started before that time ends, the newest 200 are read. When a commit has trailers and none names a session in the trace store, the line is `unknown`, so [record or import](amp.md) an Amp thread first.
3. The line's text is followed through the write and edit events of those sessions, in time order and up to the commit. An event that moves the line, quotes it, or writes the whole file again did not add it.

| Confidence | Meaning |
|---|---|
| `exact` | A recorded write added a line with this text to the file, and no later one took it out. |
| `commit_linked` | A session is linked to the commit, but no such write is recorded. The event and the prompt are left out. |
| `unknown` | No session is linked, or only one that is not known to be from this repository and holds no matching text. `Reason` says which. |

- When the file holds the same text on several lines, the lines next to each one tell them apart, up to 10 on each side. The line is `exact` only when more of the lines next to a recorded copy match than another of these lines in the file has in common with it. The answer can still be the event of another of them, so `Equal lines` gives their number.
- Each working tree is followed by itself, so an attempt in another worktree does not take a line from the session that wrote it here. When different events in two working trees match the line equally well, it is not `exact`.
- The other sessions linked to the commit are listed as `Also linked`.
- A session known only by a relative path that two files end with is not linked. For a session with no recorded remote that ran in a directory that still exists and is not a working tree of this repository, only writes with a full path in a working tree count.
- Spaces at the end of a line do not count. A line with no letter or digit, such as `}` or a blank line, is matched only together with a line next to it.
- Text is matched only by whole lines. A line that a formatter, a shell command, a person or an edit of a part of the line wrote is `commit_linked` at most, and so is a line in which redaction hid a value, and every line of a session recorded with `--metadata-only`.
- A write of the whole file counts as adding each line in it that no earlier recorded write added. So a line that a person typed before an agent rewrote the file is `exact` for that write.
- A squash merge made more than 24 hours after the session wrote the file is `unknown`, unless it has a trailer. So is a line older than a shallow clone's history.
- A line that is not committed yet is looked up in the sessions of the last 24 hours, and is `exact` or `unknown`. Every line of a file git does not track yet is such a line.
- The prompt is the last one a person wrote before the event, redacted and cut to 120 characters. For a subagent's session it is the one its parent session was given.
- The line's own text is never printed.

`--json` prints `schema_version`, `file`, `line`, `confidence`, `reason`, `commit` (`id`, `file`, `line`, or null when the line is not committed), `session_id`, `link` (`commit_trailer`, `file_overlap` or `file_overlap_unverified`), `event` (`number`, `event_id`, `type`, `tool`, `timestamp`), `prompt`, `equal_lines` (how many lines of the file have this text) and `other_sessions`.

The exit code is `0` for every confidence, and `1` when the file, the line or its git history cannot be read. A session that cannot be read is skipped.

---

## Other

### `mcp`
```
agent-strace mcp [--transport stdio] [--feedback]
agent-strace mcp feedback [--format text|json] [--issue-url N]
```
Start an MCP server that exposes your session store as queryable tools for a debugging agent: `list_sessions`, `get_session`, `search_events`, `get_session_summary`, `diff_sessions`, `health`, `skills`, and `review`. Read-only. Use the global `--trace-dir` (`agent-strace --trace-dir DIR mcp`) or `AGENT_TRACE_DIR` to pick the store. Every tool takes an optional `telemetry.intent` that never changes the answer. Client setup for Claude Code, Copilot CLI, Codex, and Gemini CLI: [mcp.md](mcp.md).

| Flag | Description |
|---|---|
| `--transport stdio` | Transport. stdio is the only one |
| `--feedback` | Add a `send_feedback` tool and append one redacted, capped JSON line per tool call to `<trace-dir>/mcp-feedback.jsonl`. Local only, stops at 1 MiB. See [Feedback](mcp.md#feedback) |

`agent-strace mcp feedback` lists that file, newest first and numbered.

| Flag | Description |
|---|---|
| `--format text\|json` | Output format (default: `text`). `json` adds each entry's `number` |
| `--issue-url N` | Print a prefilled GitHub issue URL for entry N, built locally from the redacted text. It only prints the URL. Exits 1 if there is no entry N |

### `telemetry`
```
agent-strace telemetry [status|enable|disable]
```
Show or change the anonymous product telemetry preference. Telemetry is enabled
by default outside CI, test runs and temporary home directories (see
[Throwaway environments](telemetry.md#throwaway-environments)), but events are
sent only after the one-time notice has been shown or telemetry was explicitly
enabled. The notice appears on an
interactive command, or as a hook message at the start of an interactive Claude
Code, Codex, or Gemini CLI session (see
[When sending starts](telemetry.md#when-sending-starts));
`status` says when it is still waiting for the notice, and whether the one-time
[research invite](telemetry.md#research-invite) was shown. `disable` persists an
opt-out and deletes the local anonymous installation ID. `DO_NOT_TRACK=1` or
`AGENT_STRACE_TELEMETRY=0` always disables collection;
`AGENT_STRACE_TELEMETRY=1` explicitly enables it, including in CI and those
environments. See
[telemetry.md](telemetry.md) for the exact event schema and maintainer setup.

### `update`
```
agent-strace update [--check] [--yes] [--disable-check | --enable-check]
```
Ask PyPI for the latest agent-strace, show what changed since the installed version, and upgrade with the tool that installed it. When a newer release exists, `update` lists its changes from the GitHub release notes, newest first: **Upgrade notes** in red, then **Features**, **Bug fixes**, **Docs** and **Other changes**, one line each, such as `- #1054 [hooks] record working-tree changes at session start and end`. Release pull requests and Dependabot dependency bumps are left out. Then it asks `Update agent-strace X to Y? [Y/n]` (Enter means yes), runs the upgrade, and confirms it.

| Flag | Description |
|---|---|
| `--check` | Report only: say whether a newer release exists and what changed, and upgrade nothing |
| `--yes`, `-y` | Upgrade without asking |
| `--disable-check` | Turn off the automatic check and the [new version notice](#new-version-notice) on other commands. `update` still checks when you run it. Contacts nothing |
| `--enable-check` | Turn them on again (the default). Contacts nothing |

The prompt shows only when stdin and stdout are terminals. Without a terminal and without `--yes`, `update` prints the command it would run and changes nothing.

`update` finds the installer from where agent-strace runs:

| Installed with | How it is recognised | What `update` does |
|---|---|---|
| `uv tool install` | Its environment is `uv/tools/agent-strace`, or holds `uv-receipt.toml` | Runs `uv tool upgrade agent-strace` |
| `pipx install` | Its environment is `pipx/venvs/agent-strace`, or holds `pipx_metadata.json` | Runs `pipx upgrade agent-strace` |
| pip in a virtual environment | A virtual environment's `site-packages` | Runs `python -m pip install --upgrade agent-strace` with the Python that runs agent-strace |
| `pip install --user` | The user `site-packages` | Runs the same with `--user` |
| `uvx` | An environment in uv's cache | Nothing; says to run `uvx agent-strace@latest` |
| A source checkout or an editable install | The package is not in a `site-packages` directory | Nothing; says to `git pull` |
| Anything else, such as a system Python or a virtual environment without pip | | Nothing; prints the commands for uv, pipx and pip |

The upgrade runs without a shell, with its output on your terminal. This process still holds the old version, so `update` then runs the installed `agent-strace --version` in a new process, and prints the banner and `agent-strace has been updated to Y.` only when that reports the new version. If an upgrade on Windows fails because `agent-strace.exe` is in use, run the printed command from a new terminal.

| Exit code | Meaning |
|---|---|
| 0 | Up to date, updated, declined at the prompt, or no terminal and no `--yes` (nothing changed). With `--check`: up to date |
| 1 | The upgrade failed or reported another version, or this install cannot be upgraded from here. With `--check`: a newer release exists. With `--disable-check` or `--enable-check`: the setting could not be saved |
| 2 | PyPI could not be reached or gave no version, or `--disable-check` or `--enable-check` was combined with `--check` or `--yes` |

`update` sends `GET https://pypi.org/pypi/agent-strace/json` and, only when a newer release exists, `GET https://api.github.com/repos/Siddhant-K-code/agent-trace/releases?per_page=100`. Neither carries a token; GitHub allows 60 such requests an hour from one address, and past that, or when GitHub cannot be reached, `update` prints the [releases page](https://github.com/Siddhant-K-code/agent-trace/releases) instead and the update still works. Text from the release notes loses escape sequences and control characters before it is printed. See [Update check](security.md#update-check).

#### New version notice

When a newer release is out, an interactive command ends with one line on stderr:

```text
agent-strace 0.162.0 is available (you have 0.161.0). Run 'agent-strace update' to see what changed.
```

The first notice ever adds a line on how to turn it off. The line comes from a cached answer, so the command never waits for the network: once a day at most, a command starts a background request to PyPI (3-second timeout) and waits at most 0.3 seconds for it at exit; a later run shows the result. A notice for one version shows at most once a day.

It never shows, and nothing is requested, when:

- stdout or stderr is not a terminal;
- the command is `hook`, `mcp`, `telemetry`, `update` or a [plumbing](#plumbing) command, or prints JSON, CSV, markdown or another format for programs;
- it runs in CI or another [throwaway environment](telemetry.md#throwaway-environments);
- `DO_NOT_TRACK=1` or `AGENT_STRACE_NO_UPDATE_CHECK=1` is set, or after `agent-strace update --disable-check`.

It also stays quiet in a run that showed the telemetry notice or the research invite. After the first successful interactive `setup` that configures hooks, agent-strace prints one line, once ever, asking for a star on the repository; `setup --verify`, `--managed`, `--disable-here` and `--enable-here` never show it.

The cache is `~/.agent-strace/update.json`, beside the telemetry config (the directory of `AGENT_STRACE_TELEMETRY_CONFIG` when that is set), with mode `0600`. `AGENT_STRACE_UPDATE_STATE=FILE` uses another file. It holds the latest version, when it was checked, whether the check is on, and which one-time lines were shown.

`labs` is under [Help and labs](#help-and-labs).

---

<a id="export-and-integration"></a>
<a id="annotations-and-metadata"></a>

## Plumbing

Stable commands that agent hooks, the GitHub Action, `share` and other tools call. `agent-strace --help` leaves them out and `agent-strace --help-all` lists them.

### `hook`
```
agent-strace hook [--provider claude|codex|gemini|cursor|copilot|opencode|amp] [--metadata-only] [--code-state] <event>
agent-strace hook prepare-commit-msg <file> [source] [sha]
```
Internal hook receiver used by the configurations generated by `setup`. For
agent CLI events, it reads one provider hook payload, a JSON object, from
standard input and appends the normalized event to the session the payload
names. `--provider` defaults to `claude`.

For `prepare-commit-msg`, called by the opt-in git hook installed with
`agent-strace setup --git-trailer`, it does not read standard input. It
accepts 1 to 3 positional arguments (`<file>`, optional `[source]` and
`[sha]`), skips amends, merges, squashes, rebases, cherry-picks and reverts,
and appends `Agent-Strace-Session: <session-id>` trailers to `<file>` when
active sessions in the current worktree wrote staged files. It exits 2 when
given fewer than 1 or more than 3 arguments, and exits 0 otherwise (printing
a single-line error to stderr if an internal error occurs so it never blocks
a commit).

For agent CLI events, the hook exits 0 once it reads an event name it knows,
also when it cannot record the event: it then prints
`agent-strace hook error: <reason>` on stderr, so a failure to record never
fails the agent's tool call. It exits 1 with no event or an unknown agent
event, and 2 with a `--provider` it does not know or unexpected extra
arguments.

The session ID is the first 16 characters of the agent's own session ID, and
`meta.json` keeps the whole ID, when it has at most 256 characters and no
control character, as `conversation_id`. For Amp it is the whole
thread ID, since its first 16 characters are only the time the thread was
created.

An OpenCode or Amp payload that names no session is not recorded. For the
other providers, such a payload goes to the active session: the one that the
latest `session-start` in the trace store began, which `.active-session`
names until that session ends. It is recorded there only when that session's
`meta.json` names the same agent as `agent_name`, and the hook's directory as
`attribution.working_dir`: the payload `cwd`, else the directory the hook runs
in. Otherwise it is not recorded. Every hook payload in the
[capture matrix](capture-matrix.md) recordings of Claude Code, Codex and
Copilot CLI names its session, so this serves hooks run by hand. Earlier
versions recorded such a payload in whichever session `.active-session` named,
which could be another agent's session, or one in another directory.

With `--metadata-only`, set [AGENT_STRACE_METADATA_FACTS](#push) in the
hook process to derive fixed Boolean facts before discarding content.
This also applies to metadata-only streaming. It does not enable redaction
for a full-content hook. Set the variable before capture if the local
recording itself is metadata-only. A later push cannot restore omitted text.

The hook reads the payload as UTF-8, whatever the locale. On Windows without
`PYTHONUTF8=1`, earlier versions read it with the code page, such as cp1252,
so a non-ASCII file name or prompt was recorded as other characters or not at
all. Under the C locale or in UTF-8 mode, they recorded bytes that are not
UTF-8 as lone surrogates, such as `\udce9`; such a payload is now not recorded,
as under a UTF-8 locale. Commands read the output of git as UTF-8 too, whatever
the locale.

A payload the hook cannot use is not recorded in any session: text that is not
JSON, JSON that is not an object, bytes that are not valid UTF-8, JSON nested
too deeply to parse or holding an integer with more digits than Python reads,
empty input, and a closed or unreadable standard input. The hook prints
`agent-strace hook error: payload not recorded: it is not a JSON object`
on stderr and exits 0. Nothing in the trace store records it, so `health` does
not report it. Earlier versions read such a payload as an empty one, which
names no session: `session-start` began a session with a new ID. Except for
OpenCode and Amp, the other events were recorded in whichever session
`.active-session` named, of any agent, `pre-tool` as a call to the tool
`unknown`, and `session-end` ended that session.

As the hook reads a payload, each object or array nested more than 256 levels
deep, counting the payload as level 1, becomes the string
`[NESTED TOO DEEPLY]`. An event that
would still nest more than the 128 levels the store writes, counting the event
as level 1, has each object or array deeper than that replaced by the same
string, so it keeps everything else. A tool's output and error are stored as
text, so only the 256-level cut reaches them: for an output nested deeper, the
stored text, and the `output_chars` and `output_sha256` recorded when that text
is cut, describe the output after the 256-level cut. An OpenCode `cost` too
large for a float is left out, as a negative one is.

Earlier versions stopped with a traceback and exit `1` on most of these
payloads and on that cost. They printed an error and recorded nothing for an
event that nested more than 128 levels, and stored a tool's output and error as
text with no cut by depth. When an output nested too deeply for the redactor,
they redacted it as text, where a key name such as `password` no longer marks
its value, so such a value beside the deep part was stored as sent: from about
490 levels of arrays (980 of objects) on Python 3.10 and 3.11, and about 985
levels on 3.12 and later. It is now redacted.

`--metadata-only` keeps event types, timing, IDs, tool names, model, reasons,
token counts, the digest that links an OpenCode background shell to its
completion, and the key names of tool input, and replaces every other string
value (prompts, responses, tool input and output, errors, paths, diffs) with
`[OMITTED]`. On read/fetch `tool_result` events, `--metadata-only` preserves the
line counts (`start_line`, `end_line`, `total_lines`), byte count (`bytes`),
`summary` flag, and `sha256` hash inside `read` while replacing `read.path` and
`read.url` with `[OMITTED]`. The [recorded setup](#recorded-setup) keeps each
`kind`, `scope`, `digest`, `reason` and `pinned`, with `schema` and `complete`,
and no other text. Secret redaction is always on, whatever
`AGENT_TRACE_NO_REDACT` says, and each event records `"capture": "metadata-only"`.
`setup --managed` uses it. See [Platform-team install](platform-install.md#metadata-only-capture).

With `AGENT_STRACE_ENDPOINT` set, a `--metadata-only` hook sends the collector
what [`push`](#push) sends under its metadata tier, so a collector that checks
the tier by `push`'s rules accepts what the hooks stream. The local
`meta.json` is written as without a collector, and the hooks write no event
lines, as with any collector.

- Each event goes as `push`'s line for the line the hook would have written,
  without `seq`, since it has no line number in a local file. So `read.sha256`
  and `prev_hash` are left out, each `hook_config` file's `path` and `digest`
  become `[OMITTED]`, `config_inventory` keeps no name, version or digest, `source`, `reason`, `stop_reason` and `status` go only
  as a short label (a `decision` event's `reason` never), and a negative
  `duration_ms` is left out. The line names
  the session's `tenant_id` from `meta.json`, as `push`'s lines do.
- The session metadata goes as `push`'s body, with `upload_tier: "metadata"`:
  `command`, `inventory_digest`, `tickets`, `team` and `workspace_id` are left out, and in
  `attribution` only `agent_provider` and `agent_version` keep their text. It
  has no `local_chain_ok`, since there is no local copy of the lines to verify.
- An event or a session that `push` would not send is not sent, and the hook
  prints `agent-strace: event not sent to the collector: <reason>` or
  `agent-strace: session metadata not sent to the collector: <reason>` to
  stderr. That is a session without a readable `meta.json`, with an ID
  outside the [collector contract](collector-contract.md), or with a
  `tenant_id` a receiver [may refuse](collector-contract.md#bodies-and-lines-a-receiver-may-refuse),
  and an event with no usable timestamp or `event_id`, or that names another
  session or another tenant than its session's, which the store would not
  write. The hook still exits 0.
- What goes is built from the local `meta.json`, so a hook that cannot write
  the trace store sends nothing, and prints the reason to stderr. Earlier
  versions still streamed most events in that case, such as each prompt and
  tool call, and hooks without `--metadata-only` still do.

A later `push` has none of a streamed session's lines to send: it names the
session as streamed, and does not count it as a failure. See [`push`](#push).

Without `--metadata-only`, the hooks send each event and the session metadata
as recorded, after secret redaction unless it is turned off.

After [`push on --all`](#push), each local hook also queues its session for
automatic upload, unless `AGENT_TRACE_DIR`, a workspace or `AGENT_STRACE_PUSH=0`
is set.

`--code-state` on `pre-tool` records the git state of the code as `code_state`
when the tool call runs a test or check that `review` recognizes. The hook that
records the result then adds its own `code_state`, with no flag of its own.
`setup --code-state` uses it. See [Code state around checks](setup.md#code-state-around-checks).

| Event | Recorded data |
|---|---|
| `session-start` | Start the provider-scoped session, or continue it on `resume` or `compact` and keep its metadata. Records `redaction`: `on` or `off`, the secret-redaction mode the hook wrote with, `hook_config`: the hook config files in use, each with `path`, `digest` and `agent_strace` (not for Amp), and `config_inventory`: the setup of a Claude Code, Codex or Copilot CLI session. See [Recorded setup](#recorded-setup). In a git repository, also `working_tree`: see [Recorded working tree](#recorded-working-tree). It also stores the session's [tickets](#list) in `meta.json` |
| `user-prompt` | User prompt text and available provider metadata. The session's first prompt adds the [ticket IDs](#list) it names to `meta.json` |
| `pre-tool` | Tool name and input before execution, plus `agent_id` and `agent_type` when a Claude Code or Codex subagent made the call |
| `post-tool` | Successful tool result and duration when it can be linked to the call, `read` metadata (`path`/`url`, `start_line`, `end_line`, `total_lines`, `bytes`, `summary`, and `sha256`, which is omitted for sensitive paths or redacted content) on file reads (`Read`, `read_file`, `file_read`, `view`, `open_file`, and their `mcp__<server>__` forms) and web fetches, plus `agent_id` and `agent_type` when a Claude Code or Codex subagent made the call. For Codex, Gemini CLI, Cursor and Copilot CLI, an output object with `error`, `success: false` or a non-zero `exit_code` is recorded as an error event instead. For Amp, the command's `exit_code` when the plugin sends a whole number, else `background_shell: true` on a `shell_command` or `mac_shell` result |
| `post-tool-failure` | Failed tool result as an error event |
| `shell-completion` | OpenCode only: the end of a background shell as a `shell_completion` event with `opencode_shell_ref`, `completed_at`, `status`, `exit_code` and `interrupted`, linked to the call that launched it. No output is stored. See [OpenCode](setup.md#opencode) |
| `file-write` | Provider-reported file edit |
| `stop` | Assistant response or provider stop metadata |
| `subagent-start` | Subagent start in the parent session: agent type and name, plus the child session ID and `child_link`, which says whether the child's `meta.json` was linked, for GitHub Copilot CLI and OpenCode, or the agent ID for Codex |
| `subagent-stop` | Subagent stop in the parent session, with the same fields and the stop reason when the provider sends one. For Codex, also the subagent's final message as `text` and its `agent_transcript_path`, both redacted |
| `session-end` | Finish the session the payload names, or the active session as [above](#hook), and clear its hook state. Records `duration_ms`, the time since `started_at` in `meta.json`, and stores it as `total_duration_ms`. When `started_at` is not a usable time, or is later than the end, the session still ends, `session_end` has no `duration_ms`, and `total_duration_ms` is 0. A repeated `session-end` for a session that already ended, and was not resumed since, records nothing and keeps the first end time. In a git repository, also records [`working_tree`](#recorded-working-tree) |
| `post-model-request` | Codex and OpenCode: one `llm_response` per model request with the model, status, error, turn ID and token usage, plus `agent_id` and `agent_type` for a Codex subagent's request. OpenCode's also has `model_provider`, `message_id`, `finish` and `cost_usd` |

#### Recorded setup

A `session-start` hook of Claude Code, Codex or Copilot CLI records which setup
the session started with, as `config_inventory` in the `session_start` event.
Sessions with the same setup have the same `digest`, on any machine, unless the
time limit below cut the reading short. `meta.json` holds the digest of the
latest start as `inventory_digest`.

| Key | Contents |
|---|---|
| `schema` | `1`. It changes when the rules for the digests change, and digests of different schemas do not compare |
| `agent`, `agent_version` | `claude-code`, `codex` or `copilot`, and its version. A version the agent did not report is `unknown`, with an `agent_version_reason` |
| `files` | Instruction files, rules, the files that `@path` imports name, and hook settings. Each has `kind` (`instructions`, `rules`, `import` or `hooks`), `scope` and `digest`, and `path` for a file in the repository |
| `skills` | `name`, `scope` and `digest` of each skill. The digest covers every file in the skill's folder |
| `plugins` | `name`, `scope`, `version` and `digest` of each enabled plugin. The digest covers its folder |
| `mcp_servers` | `name`, `scope`, `transport`, `program`, `package`, `version` and `pinned` of each server |
| `unread` | Settings and folders that could not be read, each with a `reason`. Absent when there are none |
| `complete` | `false` when something has a `reason` in place of a digest, or is in `unread` |
| `digest` | The digest of all of the above |

- It lists what was present, not what the agent loaded. For example, Claude
  Code reads `AGENTS.md` only in a project without a `CLAUDE.md`, and both are
  listed. Files that load later, from a subdirectory, are not listed.
- `scope` is `project`, `user`, `managed` or `plugin`. Only a `project` file
  has a path. A file outside the repository is `user`, and so is one below your
  home folder when the repository, or the working directory outside git, is
  the home folder or a folder above it. An import has the scope of the file
  that names it.
- A repository gets nothing read but its own files and the agent's own folder,
  such as `~/.claude`. What it imports from elsewhere (`@~/notes.md`), or
  reaches through a link that leads elsewhere, has the `reason`
  `outside_repository`. That includes a rules or skill folder linked to one
  that projects share. A link to a folder cannot lead into the agent's own
  folder either, since the names in it, such as those in `~/.claude/commands`,
  are yours. A link to a file there can. The repository around a worktree or a
  submodule has the same limit. Your own files can import and link to
  anything.
- No content is recorded, but a digest can confirm a guessed file. With
  `hook --metadata-only`, the trace keeps each `kind`, `scope`, `digest`,
  `reason` and `pinned`, with `schema` and `complete`. Every other text, such
  as a name, path, package, version, `transport` or `program`, is
  `[OMITTED]`. The metadata tier that `push` and `hook --metadata-only` send
  has no digest either.
- An MCP server's arguments, environment and URL are never recorded, since they
  can hold a token. `pinned` is `true` for an exact version (`npx pkg@1.2.3`,
  `uvx pkg==1.2.3`, an image with a `sha256` digest) and `false` for one that
  can change. It is `null` where the settings do not tell, as for a local
  program or a remote server. Two sessions with the same digest can have run
  different code of a server that is not pinned. A change to only the arguments
  or the URL does not change the digest.
- A digest is the first 32 hex digits of a SHA-256. In text files CRLF counts
  as LF. A commit SHA in a version is cut to 32 digits too. `.git`, `node_modules`, `__pycache__` and `.DS_Store` do not count.
- A file over 1 MiB, or a folder over 16 MiB or 2,000 files and folders, gets
  no digest. A linked folder counts each time a link leads to it. A folder of
  skills or rules with more than 2,000 files and folders is in `unread`, and
  so is a settings file over 1 MiB (8 MiB for `~/.claude.json`) or one that
  names more than 2,000 servers or plugins. One session start reads at most
  64 MiB and 20,000 entries: files, folders, and the names that settings and
  imports hold. What is left out at one of these limits has the `reason`
  `too_large`.
  After 2 seconds the reading stops, and what is left out has the `reason`
  `too_slow`. When that happens depends on the machine and how busy it is, so
  a list cut short by time can have another digest at the next start or on
  another machine.
- Codex settings are TOML, which Python 3.10 cannot read. There, `unread`
  names them.
- Codex does not tell hooks its version, so it is read from the first line of
  the session's transcript, and is `unknown`, with the reason
  `not_reported_on_resume`, on a resume or compact.
- Claude Code's version is read from `AI_AGENT`, else `CLAUDE_CODE_VERSION`,
  and Copilot CLI's from `COPILOT_CLI_BINARY_VERSION`. A reported version also
  fills `attribution.agent_version` in `meta.json`.

For Codex, the local `session-end` hook may check the active rollout for an
[assertion's original line number](security.md#codex-assertion-locations).

`post-tool` stores the tool's output as the event's `result` text, and
`post-tool-failure` as its `error` text. Output the agent sends as a string is
stored as sent. Output it sends as an object or list, such as Claude Code's
Bash `{"stdout": ..., "stderr": ..., "interrupted": ..., "isImage": ...}`,
Claude Code's Read `{"type": "text", "file": {...}}` or Codex's
`{"exit_code": ..., "output": ...}`, is stored as compact JSON with the
agent's field names and order, for example
`{"stdout":"hi","stderr":"","interrupted":false,"isImage":false}`. Bash output
is stored as the whole object, not just its streams, so `interrupted`, an exit
code and any other field the agent sends are kept. Secrets are redacted in the
object, field by field, before it is written as JSON. Then a result longer
than 1000 characters, or an error longer than 500, is cut to exactly that
length. The cut keeps the start and the end of the output, joined by
`... (N characters cut) ...` and closed with `... (truncated)`, so the
summary line a test runner prints last is kept. For one [local Claude Code
pytest failure](security.md#claude-code-pytest-errors), the preview can omit
the setup banner to fit the failure and summary within that limit.

A cut result or error also records the whole output: its length in
characters as `output_chars`, and the SHA-256 of its UTF-8 text, after secret
redaction, as `output_sha256`. For output sent as a string with no secrets in
it, that is the SHA-256 of the output itself, so a full copy kept elsewhere,
such as a CI log, can be matched to the event. `hook --metadata-only` records
`output_chars` but no digest. Output within the limit has neither field.

A cut result of a shell command that runs a test, also behind a wrapper or in
one `bash -c` script, records `output_counts`: what the unittest, pytest, Jest
and Vitest summaries in the whole output say.

```json
"output_counts": {
  "found": 1,
  "summaries": [{"runner": "pytest", "counts": {"passed": 212, "skipped": 3}}]
}
```

`found` is how many summaries there are, and `summaries` holds the first 8. An
entry can also have `line` (the Jest or Vitest line it is from), `result`
(unittest's own word), and `stopped_early`, `coverage_missed`, `no_tests` or
`unparsed`, which are `true` or left out. The field holds only numbers and these fixed
words, so it is counted before secrets are redacted. It is left out for a
failed call, for output that reports a failing exit code or that the agent says
it cut itself, and with `hook --metadata-only`. It describes the output that the hook received: an
agent that shortens a long output in the middle without saying so can hide a
summary. [`push --verification`](#push) makes its label from it. See
[ADR-0019](https://github.com/Siddhant-K-code/agent-trace/blob/main/ADRs/0019-count-before-cut.md).

The `capture` section of `.agent-strace.yaml` (or `.agent-strace.yml` or
`.agent-strace.json`) in the agent's working directory changes the limits:

```yaml
capture:
  tool_output_chars: 4000   # a result; default 1000
  tool_error_chars: 2000    # an error; default 500
```

Each is a whole number from 200 to 100000. A number outside that range is
moved to the nearest bound, and any other value keeps the default; the hook
prints a line on stderr for either. A larger limit keeps more of each output
and makes the trace larger. The config file is one of the files that control
capture, so [`audit`](#audit) reports a session that changes it.
Hooks in 0.121.1 and earlier stored an object as a
Python `repr`, such as
`{'stdout': 'hi', 'stderr': '', 'interrupted': False, 'isImage': False}`.
Sessions recorded then keep that text, and readers that look inside a result,
such as the test-runner summary, read both forms.

Provider-specific aliases in generated configurations are normalized to these
events. Prefer `agent-strace setup --cli PROVIDER` over invoking `hook`
manually. See [setup.md](setup.md) for provider event coverage and generated
configuration paths.

#### Recorded working tree

An edit made through the shell leaves no file event: `sed -i`, `cp`,
`python - <<E` and a script can all write a file that the trace never names. So
the `session-start` and `session-end` hooks record what differs from `HEAD` in
the git working tree, as `working_tree`. [`explain`](#explain),
[`health`](#health) and [`review`](review.md#files-changed-with-no-recorded-write)
compare it with the file events.

```json
"working_tree": {
  "version": 1,
  "head": "1f0c2e9a7b3d",
  "changes": [
    {"path": "invoice.py", "added": 7, "removed": 4},
    {"path": "notes.txt"}
  ],
  "tree_digest": "9b2f6c0d4e8a71335c1f0a9be27d6641",
  "since_start": [{"path": "invoice.py", "added": 7, "removed": 4}],
  "state_digest": "51d0c7e2a94b6f3808be4d17c2f59a60",
  "duration_ms": 82
}
```

| Key | Contents |
|---|---|
| `version` | `1`. It changes when the format of the record changes |
| `head` | The first 12 digits of the `HEAD` commit |
| `changes` | What differs from `HEAD`, untracked files included, with git's line counts. An untracked or binary file has no counts, and a deleted one has `deleted`. Paths are relative to the root of the repository |
| `tree_digest` | The first 32 hex digits of a SHA-256 of `changes` and of the content IDs of those files, so an edit that keeps the counts changes it. A file on the [sensitive list](#audit) has no content ID |
| `directory` | The session's directory in the repository, when it is not the root |
| `root` | The real path of the repository, only when the session's directory was reached through a symlink |
| `since_start` | Only at the end: the files whose content is not what it was at the start. It has no counts for a file that was already changed at the start, or when `HEAD` moved. `links` names the tracked symlinks that lead to the file, so an edit through one counts |
| `state_digest` | The first 32 hex digits of a SHA-256 of the state file described below, as the start wrote it and as the end read it. When the two differ, something else changed the file and the session is not compared: `health` shows `state changed` |
| `duration_ms` | How long the capture took, in milliseconds |
| `unavailable` | In place of `head`, `changes` and `tree_digest`, why there is no state: a [code state reason](setup.md#code-state-around-checks), such as `timeout` or `unsupported` |

- A file that was changed before the session and not touched since is not in
  `since_start`.
- When `HEAD` moved, `since_start` has the uncommitted files, and the files of
  commits, amended commits and reverts made in this checkout, read from the
  reflog. What a pull, a merge, a rebase, a cherry-pick or a checkout brought in
  is left out. `git merge --squash` and then `git commit` looks like any commit,
  so its files are listed.
- A file on the [sensitive list](#audit) that was already changed at the start is
  compared by its size and time.
- A `resume` starts from a new state, unless the run before it never ended.
  Then, and with `compact`, the first state is kept.
- The end records nothing when there is no state of the start, such as after a
  start that was `unavailable`.
- With `AGENT_TRACE_DIR` outside the repository, a session that ends in another
  repository, such as one nested in the first, is not compared.
- No file content is stored. The start hook keeps the content IDs in a state
  file in the trace directory, readable only by you, until the session ends.
- Git runs under the rules of the [code state](setup.md#code-state-around-checks)
  capture: on a temporary copy of the index and the config, never with a
  command that the repository's own config names, and with the same
  unsupported repositories. Its limits are 1 second at the start, 0.8 seconds
  at the end and 1,000 changed files. On Linux and macOS, git and the temporary
  copies do not outlive a hook that the agent stops, and are gone about a
  second after one that it kills with SIGKILL.
- Set `AGENT_STRACE_WORKING_TREE=0` in the environment of the hooks to turn it
  off, such as in a very large repository.
- Nothing is recorded outside a git repository, for a directory that no longer
  exists, with `--metadata-only`, or when
  `AGENT_STRACE_ENDPOINT` sends events to a collector. `share`, HTML replays,
  `export --anonymize`, and OTLP and EU AI Act exports leave it out.
- A session that never ends, such as one whose terminal was closed, has nothing
  to compare. A person, or another session in the same checkout, can also have
  made the change.

### `pr-comment`
```
agent-strace pr-comment [SESSION_ID] [--dry-run] [--platform github|gitlab]
                           [--repo OWNER/REPO] [--pr NUMBER]
                           [--api-url URL] [--share-url URL]
                           [--review] [--fail-on STATUSES]
                           [--min-confidence low|medium|high]
                           [--findings NAMES] [--config FILE]
                           [--evidence-packet FILE] [--cognitive-debt FILE]
                           [--cognitive-debt-mode report|check]
                           [--artifact-url URL]
                           [--commits RANGE] [--otel-logs FILE]
                           [--agent-trace-records FILE]
                           [--from-note] [--entire] [--strict-links]
                           [--ci-checks] [--coverage FILE]
                           [--disclosure off|report|check] [--pr-body FILE]
```
Post a structured session summary to the current branch's open pull request or
merge request. The comment includes duration, estimated cost, model, status,
tool calls, files read and changed, phases and test runs, context resets,
lint findings, errors, redundant reads, and replay commands. An embedded
marker makes repeated runs update the existing comment.

```
$ agent-strace pr-comment --dry-run
<!-- agent-trace-pr-comment -->
## agent-trace session summary

| | |
|---|---|
| **Session** | `11111111-2222-33` |
| **Duration** | 1.5 s |
| **Cost** | not captured: no model or token usage recorded |
| **Tool calls** | 2 |
| **Model** | not captured |
| **Status** | completed |

### What the agent did
- Read 0 files, modified 1
- Modified: `app.py`
- Phases: implement → verify (1 test run)

### Flags
- ✅ No redundant reads
- ✅ No lint violations
- ✅ No errors
...
```

With `--review`, the comment leads with the check result and why, then the
evidence headline, each linked session with its source (agent-trace session,
review note, or Entire checkpoint) and how it was linked, and the five
findings. Collapsed blocks follow, as in the [GitHub Action](review.md#github-action)
comment: where each finding comes from, what failed, gaps in the recording,
the turns at a glance, and where the time went. The session table, file
activity, flags, and replay commands come last, in a collapsed **Session details** block, where the Cost and Model rows are
left out when no linked session captured them. Every linked session is
summarized. Without `--review`, the layout is unchanged.

Without a session, `pr-comment` exits 1 with `No agent-trace sessions found`.
With `--review` and no linked session, it still renders: the comment says no
agent-trace session was linked, shows the five findings as the review reports
them (all `inconclusive`, low), and lists external evidence from `--commits`,
`--otel-logs` and `--agent-trace-records`. It has no session table, file activity, flags, or replay
commands. This covers a Copilot cloud agent pull request, whose job leaves no
session in the repository. Errors include [failed model requests](production.md#session-error-counts); for a session recorded by an earlier version,
the comment shows the larger of the stored count and the count from its
events.

Cost is shown only when the trace records a model name or token usage, and
then as an estimate (see [`cost`](#cost)). Otherwise the comment says `not
captured`; GitHub Copilot CLI hooks, for example, carry neither. The model row
says `not captured` when no event names a model. Files read and modified use
the same evidence as the reviewability Scope finding: file and edit tool events
plus the files shell commands read or wrote. A text editor `view` counts as a
read, not a modified file. Paths are shown relative to the session's working
directory (`/tmp` and `/private/tmp` are the same directory on macOS); paths
outside it keep only their last three components, and a path under a home
directory keeps what follows the home directory. The user name and email
addresses in a path are masked.

| Flag | Description |
|---|---|
| `SESSION_ID` | Explicit session ID or prefix. Otherwise the sessions attributed to the current branch; when none is, the session that started closest to the head commit, else the latest session. With `--review`, sessions are linked as [`review`](#review) links them. |
| `--dry-run` | Print the comment instead of posting it. It sends no request to GitHub, GitLab or a git remote. Each read that needs one is skipped, with a line on stderr: with `--ci-checks`, `pr-comment: CI checks not read in a dry run`, and the comment says `CI could not be read: a dry run sends no request.`; in a GitHub merge queue job, the head branch of the pull request the queue branch tests is not read, so sessions are linked by the files it changes and not by branch; in an Actions job, an Entire checkpoint signature that git cannot check here is not checked with GitHub; and in a CI job, a commit a check ran on that the clone lacks is not fetched, so the tested code is compared as unknown. Apart from what these reads change, the comment is the one a run without `--dry-run` posts. |
| `--platform github\|gitlab` | Review platform (default: `github`) |
| `--repo OWNER/REPO` | Override the repository/project inferred from CI or the git remote |
| `--pr NUMBER` | Override the PR/MR number inferred from CI or the current branch |
| `--api-url URL` | GitHub Enterprise or self-hosted GitLab API base URL |
| `--share-url URL` | Optional HTML replay URL; `{session_id}` is replaced for each session. Default: `AGENT_STRACE_REPLAY_URL`. A URL that is not http or https with a host is left out. |
| `--review` | Lead the comment with the [reviewability](review.md) check result and findings, move the session summary into a collapsed block, and exit 1 when the threshold fails |
| `--fail-on STATUSES` | With `--review`: statuses that fail (default: `missing`). See [`review`](#review). |
| `--min-confidence low\|medium\|high` | With `--review`: lowest confidence that can fail (default: `medium`) |
| `--findings NAMES` | With `--review`: findings the threshold applies to (default: all) |
| `--config FILE` | With `--review`: config file with a `review` block (default: `.agent-strace.yaml` if present) |
| `--evidence-packet FILE` | With `--review`: list the evidence packet. See [`review`](#review). |
| `--cognitive-debt FILE` | With `--review`: add the cognitive debt result from a schema v1 JSON report |
| `--cognitive-debt-mode report\|check` | With `--review`: `check` fails unless the cognitive debt result is a pass (default: `report`) |
| `--artifact-url URL` | With `--review`: https URL of the uploaded artifact |
| `--commits RANGE` | With `--review`: add external evidence from commit trailers. See [`review`](#review). Ignored without `--review`. |
| `--otel-logs FILE` | With `--review`: add external evidence from a Claude Code OpenTelemetry export. Ignored without `--review`. |
| `--agent-trace-records FILE` | With `--review`: add external evidence from [Agent Trace](git-ai-and-agent-trace.md) records. Ignored without `--review`. |
| `--from-note` | With `--review` and no session linked: read the findings from the [review note](review.md#review-notes) on the head commit. The comment says they were reported by the author's machine. Exits 2 without `--review`. |
| `--entire` | With `--review`, when no session is linked by name, by branch or by the pull request's changed files: read the findings from the Entire checkpoints that `Entire-Checkpoint` trailers in `--commits` name, as [`review --entire`](#entire-checkpoints-in-review) does. The comment says the findings read the Entire checkpoints named in the pull request's commits, which the author reports, and quotes no transcript text. When no checkpoint can be read, the comment is the one without `--entire`, which with `--from-note` reads the review note. Needs `--review` and `--commits`. Exits 2 otherwise, and for an invalid or unreadable `--commits` range or one of more than 500 commits, as `review --entire` does. |
| `--strict-links` | With `--review`: refuse sessions linked only weakly, as [`review --strict-links`](#review) does. The comment lists them as refused and summarizes only the sessions kept. Exits 2 without `--review`. |
| `--ci-checks` | With `--review`: also read the GitHub check runs and commit statuses on the head commit, as [`review --ci-checks`](#review) does. Needs `GITHUB_TOKEN` or `GH_TOKEN` with `checks: read` and `statuses: read`. Exits 2 without `--review`. |
| `--coverage FILE` | With `--review`: list the changed source files the coverage report shows with zero executed lines, as [`review --coverage`](#review) does. Exits 2 without `--review`. |
| `--disclosure off\|report\|check` | With `--review`: the [disclosure check](review.md#disclosure). See [`review`](#review). |
| `--pr-body FILE` | With `--review` and the disclosure check: the PR description to match. See [`review`](#review). |

With `--review`, the comment is still posted or updated when the check fails.
The exit code then follows the threshold and the cognitive debt and disclosure
checks.

On success `pr-comment` prints `Created agent-trace comment on PR #N.` or
`Updated agent-trace comment on PR #N.` (`MR` on GitLab). It exits 1 when the
comment is not posted: no token, no valid repository, no open pull or merge
request for the branch, or a failed API request, each printed as
`pr-comment: REASON`. It also exits 1 with `Session not found: ID`. With
`--review`, exit 1 can also be a posted comment whose check failed; the
success line tells the two apart. It exits 2 for a flag used without
`--review` that needs it, an invalid threshold, a missing `--config` or
unreadable `--pr-body` file, an artifact URL that is not https, or an
`--entire` range it cannot read. A missing `--evidence-packet`, `--coverage`,
`--otel-logs` or `--agent-trace-records` file, or a missing `--cognitive-debt` file in
`report` mode, does not change the exit code; the comment reports it.

With `--review` on GitHub, and without `--repo`, `--pr` or `--api-url`, a
`change-record.json` written with `review --approvals` and named in
`AGENT_STRACE_APPROVAL_RECORD` adds an **Approvals on the reviewed head**
table: minutes to approve, lines and files changed, comments and earlier
reviews. A record for another repository, pull request or head, or over
4 MiB, is ignored. The Action sets it with `review-approvals`.

GitHub uses `GITHUB_TOKEN` or `GH_TOKEN`. GitLab requires a writable project or
personal access token in `GITLAB_TOKEN`, `GITLAB_ACCESS_TOKEN`, or
`PRIVATE_TOKEN`; GitLab job tokens cannot write merge-request notes. Tokens are
read only from the environment. A token with a character that is not printable
ASCII, such as a trailing newline, is refused before any request, and the
error does not repeat it.

Without `--repo`, the repository is `GITHUB_REPOSITORY` (GitLab:
`CI_PROJECT_PATH`); on GitHub, then the repository in the `GITHUB_EVENT_PATH`
event and the `upstream` remote; then `origin`. A GitLab project can be
nested, as `GROUP/SUBGROUP/PROJECT`. Without `--api-url`, the API is
`GITHUB_API_URL` (GitLab: `CI_API_V4_URL`), else `https://api.github.com` or
`https://gitlab.com/api/v4`. Without `--pr`, the number is the pull request
in the `GITHUB_EVENT_PATH` event (GitLab: `CI_MERGE_REQUEST_IID`). Otherwise
`pr-comment` asks the API for the open pull or merge request of the current
branch. On GitHub its head owner is the event's head repository owner, else
the owner in `GITHUB_HEAD_REPOSITORY`, else the owner of the remote the branch
tracks, else the repository owner. The branch and head commit come from the
CI variables in [how sessions are linked](review.md#how-sessions-are-linked),
else the checked-out branch and `HEAD`. In a GitHub merge queue job, the
branch is the head branch of the pull request being merged; see
[merge queues](review.md#merge-queues).

The request that creates or updates the comment does not follow redirects, so
pass the final API URL. The GETs that find the pull or merge request and list
its comments follow a redirect only to the same scheme, host and port.

### `export`
```
agent-strace export <session-id> [--format json|csv|ndjson|otlp|otlp-genai|temporal|eu-ai-act|ocsf|aw-session|autofa|atif|task]
                    [--endpoint URL] [--header 'NAME: VALUE'] [--service-name NAME]
                    [--protocol http/json|http/protobuf] [--agent-id ID]
                    [--include-subagents] [--anonymize] [--anonymize-config FILE | --relative-tags FILE]
                    [--dry-run] [--label pass|fail]
                    [--label-from review] [--output FILE]
agent-strace export <session-id> --format task --commits RANGE [--include-prompt]
                    [--split] [--output FILE]
agent-strace export --format eu-ai-act --all [--since DURATION_OR_DATE]
                    [--until DURATION_OR_DATE] [--output FILE]
agent-strace export --format changes|changes-csv --since DURATION_OR_DATE [--until DURATION_OR_DATE]
                    [--change-records DIR] [--sample N [--seed S]] [--output FILE]
agent-strace export [<session-id> | --since Nd] [--scores] [--metrics]
                    [--backend otlp|langfuse] [--langfuse-host URL] [--otlp-endpoint URL]
```
Export a session. See [production.md](production.md) for per-backend OTLP setup.

| To | Use |
|---|---|
| Read or process the raw events | `--format json` (the default), `ndjson` or `csv` |
| Send spans to an OpenTelemetry backend | `--format otlp-genai --endpoint URL`, or `otlp` or `temporal` |
| Send what the agent did to a SIEM or a data lake | `--format ocsf` |
| Keep EU AI Act logging evidence | `--format eu-ai-act`, one session or `--all` |
| Grade a session with `gh aw graders run` | `--format aw-session` |
| Add a session to an NVIDIA AutoFA dataset | `--format autofa` |
| Give a session to a tool that reads ATIF | `--format atif` |
| Run the session's task again, against another model or instructions | `--format task --commits RANGE` |
| List every change merged in a period, with its evidence | `--format changes --since DATE`, or `changes-csv` |
| Send eval scores or behavioral metrics | `--scores`, `--metrics`, `--backend` |
| Share a session without the user, host and home paths | `--anonymize` |

`--format ocsf` writes what the agent did as [OCSF](https://schema.ocsf.io/1.10.0)
1.10.0 events, one JSON object per line, to `--output` or to stdout, for a SIEM
or a data lake such as Amazon Security Lake:

| In the trace | OCSF class | Activity |
|---|---|---|
| Shell command | Process Activity (1007) | Launch |
| File read, write, edit or delete | File System Activity (1001) | Read, Create, Update, Delete or Rename; one record per file |
| Any other tool call, such as an MCP tool or a web fetch | API Activity (6003) | Other, named `Call` |

A tool call and its result are one record. `status_id` and `exit_code` are there
only when the trace recorded a failure, a success or an exit code. A write is an
Update unless the trace says that it created the file. Prompts, model requests,
session boundaries and other events have no record; the counts are printed to
stderr.

| Attribute | Value |
|---|---|
| `metadata.uid`, `original_event_uid`, `correlation_uid` | the session and event ID (with `:2`, `:3` for more files of one patch), the event ID, the session ID |
| `metadata.tags` | `agent_strace.previous_hash`, the event's `prev_hash` in the [hash chain](#verify) |
| `actor.application`, `actor.session` | the agent and the session |
| `actor.user` | the user, only from explicit attribution such as `actor_id`, never the OS user |
| `ai_agent`, `ai_capability` | the agent with its version and the last recorded model; the tool with its MCP server |
| `process.uid` | the ID of the call, because a trace has no PID for a command |
| `device`, `src_endpoint` | the recorded host, or the name `unknown` |

Text is written as stored, after redaction. `--anonymize` replaces the user, the
host and the paths as it does for JSON, and still writes to stdout without
`--output`. `watch --stream-to` does not write OCSF.

`--format aw-session` writes the session as a GitHub Agentic Workflows
`aw_session.jsonl` file (Unified Agent Session file-format version 1, ending
in a `session.checkpoint`), to `--output` or to stdout, so
`gh aw graders run` can grade a session recorded outside GitHub Actions. It
prints how many records it wrote, how many model requests recorded token
usage, and the events it did not export. See
[Export a session for gh-aw](gh-aw.md#export-a-session-for-gh-aw).

`--format autofa` is experimental: its fields may change. It writes the
session as one line of the standalone trajectory JSONL that NVIDIA AutoFA's
generic file loader reads for failure discovery, to `--output` or to stdout.
The row has AutoFA's identity columns (`model_id`, `benchmark` `agent-strace`,
`problem_id` the session ID, `run_idx` 0), `question` (the first prompt) and
`steps`: user and agent messages, one agent step per tool call with its
result or error as the `observation`, and one environment step per error
that is not a tool's. A step has `is_error` only when a failure was recorded
and `exit_code` only when one was, and no step says a call succeeded.
`--label pass` or `--label fail` writes `is_correct` and `reward` (true and
1.0, or false and 0.0). Without `--label` the outcome is unknown to AutoFA,
and discovery needs failed rows. `--label` is refused with any other format,
and `--anonymize` with this one. Build a dataset with one line per session:

```
agent-strace export <session-id> --format autofa --label fail >> rollouts.jsonl
```

`--label-from review` derives the outcome from the same deterministic findings
as [`review`](review.md) on that session instead of a manual label. Validation
`present` at `medium` or `high` confidence writes `pass` (true and 1.0),
`missing` or `partial` writes `fail` (false and 0.0), and `inconclusive` leaves
the outcome unknown, with the reason recorded. A `pass` means the session's own
evidence held up, not that the code is right. AutoFA's generic JSONL loader
rebuilds each row from its fixed columns, so a `checks` field on the row would
be dropped; the checks are written to a side file keyed by `problem_id`
instead: `rollouts.checks.json` next to `--output rollouts.jsonl`, or
`autofa-checks.json` in the current directory when writing to stdout. Each
entry holds every review finding's status and confidence, the integrity facts
(none are recorded yet), and the reason when no label was written. The side
file is read and updated before the row is written, so a side file that is not
a JSON object stops the export with no row written, and appending more sessions
to the same dataset adds one entry per `problem_id`. `--label-from` is refused
with any other format, and with `--label`:

```
agent-strace export <session-id> --format autofa --label-from review >> rollouts.jsonl
```

AutoFA's JSONL loader takes the model and benchmark from an
`eval_metadata.json` in the same folder, such as
`{"model": "claude-sonnet-4-6", "benchmark": "agent-strace"}`, not from each
row; without it they are `unknown` and `gym`. The row holds prompts,
responses, tool arguments and results as stored, after agent-strace's
redaction, and AutoFA's discovery sends trace content to the model provider
it is configured to use. Read the file before you share it.

`--format atif` writes the session as an ATIF v2.0 trajectories document
(Agent Trajectory Interchange Format, `.atif.jsonl`), to `--output` or to
stdout, so a tool that reads ATIF can take the session directly. Prompts are
`user` steps, each model turn is an `agent` step with its tool calls as
actions and their results or errors as the actions' output, and errors that
are not a tool's are `system` steps. A subagent recorded inside the session
is a child trajectory. Times, token counts, costs, exit codes and failures
are written only when the trace recorded them. Long values are cut to a
preview so no line is over 15 MiB. IDs, names, codes, paths and times are
not cut, so a session with a record they alone put over 15 MiB is refused in
one line.
`--anonymize` anonymizes the session first, and `--include-subagents` is
refused. Check a document with the official validator,
`atif validate --strict session.atif.jsonl`. See
[ATIF export](atif.md) for the mapping and the fields that do not map:

```
agent-strace export <session-id> --format atif --output session.atif.jsonl
```

`--format task` writes the session as a task that someone can run again, for
example against another model or instruction file. It is one JSON line in the
layout of public task sets such as [SWE-smith](https://arxiv.org/abs/2504.21798),
to `--output` or to stdout. Run it in a clone that has the session's start
commit and the range:

```
agent-strace export <session-id> --format task --commits origin/main..HEAD --include-prompt >> tasks.jsonl
```

**The line holds the reference patch and the test patch.** Do not put it
anywhere the agent that is replayed can read it. `--split` with `--output
task.jsonl` writes two files instead: `task.jsonl` is safe to show the agent, and
`task.grading.jsonl` is for the grader only. Both have the `instance_id`. Each
run replaces both files, so give every session its own `--output` and join the
files afterwards.

| Field | With `--split` | Contents |
|---|---|---|
| `schema_version` | both | `agent-strace-task/0`. The fields may still change |
| `instance_id` | both | the session ID |
| `repo` | task | `owner/name` from the recorded remote |
| `base_commit` | task | the full ID of the commit the session started on |
| `created_at` | task | when the session started |
| `problem_statement` | task | the first prompt, with `--include-prompt`. Without it the field is empty and `problem_statement_reason` says why, because a prompt can hold private text |
| `environment` | task | `runners` (labels such as `pytest`, never the command), `agent`, `agent_version`, `models` and `instructions`: the `kind`, `scope`, `path` and `digest` of each instruction file in the [recorded setup](#recorded-setup) |
| `patch`, `test_patch` | grading | git's diff of `--commits`, with the test files apart from the rest |
| `FAIL_TO_PASS` | grading | the tests that failed before the session's first edit and passed in its last run |
| `PASS_TO_PASS` | grading | the tests that passed in both |
| `outcome` | grading | what became of the session's lines in the 14 days after merge, as [`cognitive-debt`](cognitive-debt.md) finds it from the local clone: `state` is `reverted`, `fixed`, `rewritten` or `untouched`, and `days` is `14`. `null` when that is not known |

For example, a session that ran `python -m pytest -v`, saw `test_strip` fail,
edited `parser.py` and ran it again, committed on a branch off `main`:

```
$ agent-strace export <session-id> --format task --commits main..HEAD \
    --include-prompt --split --output task.jsonl
Task written to task.jsonl, and its reference patch and tests to task.grading.jsonl
  Base 2af196ceafd1, 1 changed and 0 test files, 1 tests to fix, 1 to keep passing
$ cat task.grading.jsonl
{"schema_version":"agent-strace-task/0","instance_id":"<session-id>","patch":"diff --git a/parser.py b/parser.py\n...","test_patch":"","FAIL_TO_PASS":["tests/test_parser.py::test_strip"],"PASS_TO_PASS":["tests/test_parser.py::test_plain"],"outcome":null}
```

- `--commits` is required, because a diff rebuilt from recorded edits misses
  what a shell command changed. The diff starts where the range's branch left
  the other side, as in a pull request. That must be the commit the session
  started on, so that `base_commit` with both patches is the end of the range.
  Any other range is refused, and the error names the one that works, if any.
- The tests come from the session's own runs of pytest, `go test`, jest or
  vitest, and need output that names each test, such as `pytest -v` or
  `pytest -rA`. They are not run again, so an edit after the last run, or in
  the range but not in the session, is not covered.
- A session is refused, with the reason, when it has no named results from
  before its first edit (`no_baseline`), when no test went from failing to
  passing, or when it did not record its start commit or that commit is not
  in the clone. The line is `Error: <session-id> cannot be exported as a
  task: <reason>`, and the exit code 1.
- Uncommitted changes that were there when the session started are not in
  `base_commit`.
- The patch is the content of the repository. It is not redacted. Changed files
  that can hold secrets, such as `.env`, are listed on stderr, so check them
  before you share the task.

`--format changes` lists every change merged to the default branch in a period,
with the evidence each one has. A change-management test, such as the one for
SOC 2 CC8.1, starts from such a list and follows a sample of it. Run it in a
clone of the repository, and fetch the branch and the
[review notes](review.md#review-notes) first:

```
git fetch origin
git fetch origin refs/notes/agent-strace:refs/notes/agent-strace    # fails when nobody pushed a note
agent-strace export --format changes --since 2026-10-01 --until 2026-12-31 \
  --change-records /mnt/audit/agent-trace --sample 25 --seed 2026-Q4 --output changes.jsonl
```

The first line is the header. Then comes one row per pull request merged in the
period, by merge time (`"record": "change"`), and after them one row per commit
on the branch that no merged pull request covers (`"record": "direct_change"`).
`--format changes-csv` takes the same flags and writes the same as CSV: the
header as `# name,value` rows, then a table.

| Field of a row | Contents |
|---|---|
| `number` | the pull request, or `null` for a direct change |
| `merge_commit`, `commits` | the commit that merged it, and all its commits in the branch's own (first-parent) history |
| `merged_at`, `time_from` | when it was merged, in UTC, and where that time is from: `github`, `commit` or `estimate` |
| `authors` | the pull request author's login from GitHub, else the git author names of the commits |
| `agent_sessions` | the linked sessions, each with its `link`: `commit_trailer` (`Agent-Strace-Session`, `Amp-Thread-ID`, `Claude-Session` or `Agent-Logs-Url`), `review_note`, `change_record`, or `merged_lines` when the commit adds lines that a session in the trace store wrote, matched as [`cognitive-debt`](cognitive-debt.md) does |
| `review` | `result` is the gate's `pass` or `fail` from the change record. From a [review note](review.md#review-notes) alone it is `null`, with the status of each finding, because a note has no threshold. A record of an earlier head (`covers_merged_head` `false`) gives no verdict here |
| `change_record` | the record's `path` in `--change-records` and its `sha256`, `intact` when it still matches its own digest, and `covers_merged_head` when it was written for the pull request's last commit |
| `approval_independent` | `yes`, `no`, `unknown` or `none`, from the record's [`approval` block](review.md#approvals). `null` when it did not read approvals, or is of an earlier head |
| `tickets` | the [ticket IDs](review.md#tickets) in commit subjects, pull request titles and branches (by `tickets.patterns` in the current directory's config file), linked sessions and the change record |
| `sampled` | only with `--sample`: whether the draw picked the row |

The header has the repository, the branch and its last commit (`tip`) with its date, the
period with its time zone (always UTC), the git and API queries, when the export
ran, the row counts, the sample and `limits`: what the list does not show.
`rows_sha256` is the SHA-256 of everything after the header, so a saved file
can be checked later:

```
tail -n +2 changes.jsonl | shasum -a 256     # JSON lines
grep -v '^"# ' changes.csv | shasum -a 256    # CSV
```

- With `GITHUB_TOKEN` or `GH_TOKEN` and an `origin` on github.com, GitHub says
  which pull requests were merged and which commits they brought in. That takes
  one request per 100 pull requests updated since `--since`, one per rebase merge
  and one per direct change. When a commit cannot be looked up, for example at the
  rate limit, no other one is asked about: the rest are listed as direct changes,
  and `limits` says how many. Without a token nothing leaves the machine, and pull
  requests are found from the merge and squash messages of GitHub, GitLab,
  Bitbucket, Gitea and Azure Repos.
  That is less exact: an issue number at the end of a subject reads as a pull
  request, and a rebase merge as direct changes. The header says which was used.
- The branch is read as `origin` has it, so commits that were not pushed are not
  listed.
- Git does not record when a commit was pushed. Without a pull request's merge
  time from GitHub, a commit counts at its committer date. A date that does not
  fit between those of the commits around it is wrong. Such a commit is listed
  when it can be from the period, with the nearest time that fits (`estimate`),
  so that a wrong date does not hide it. It can then be in two periods.
- A merge of the shared branch into a local one, by `git pull` or `git merge main`,
  has the local commits as its first parent and the shared branch as its second. When
  it is pushed as the branch itself, the commits on both sides are listed. It is
  known by the subject git gives it. For any merge that brought in commits whose
  messages name numbers without a row, `limits` has a line.
- `--change-records DIR` reads the `.json` files in DIR and below it that
  [`review --change-record`](review.md#change-record) wrote, matched by
  repository and number. When a pull request has several, the one for its last
  commit is used, then one with approvals, then the last by path. A record that
  was edited is listed with `intact` `false`, and what it says is not used. A
  digest that matches shows that the record is consistent, not who wrote it. Links
  and files over 4 MiB are not read.
- `--sample N` marks N pull requests and leaves the other rows in place. The pull
  requests, by merge time, are cut into N groups of equal size, and Python's
  `random.Random(SEED)` draws one in each, where SEED is the string in
  `sample.seed`. So the same pull requests and seed give the same sample on
  every Python version.
  Without `--seed`, a random seed is made up and written to the header. Direct
  changes are not drawn from: look at each one. The sample is for your own
  control testing. An external auditor draws their own.
- The export stops, and writes nothing, when GitHub's list of pull requests cannot be
  read, when a shallow clone starts inside the period, or when the trace store cannot be read.
- It reads only. It holds no prompt text, commit messages or email addresses, and
  it never changes a gate. In CSV, every field is quoted, and one that a
  spreadsheet would run as a formula starts with `'`.

`--format otlp-genai` writes OTLP/HTTP JSON that follows the OpenTelemetry
GenAI semantic conventions, with additive OpenInference attributes: an
`invoke_agent {agent}` root span, `chat {model}` model request spans and
`execute_tool {tool}` tool spans, with `gen_ai.provider.name` (and the
deprecated `gen_ai.system`). These names replaced `gen_ai.agent.session`,
`gen_ai.client.operation` and `gen_ai.tool.call/{tool}`. The root carries the
conversation as `gen_ai.input.messages` and `gen_ai.output.messages`, and each
tool span its input and result as `gen_ai.tool.call.arguments` and
`gen_ai.tool.call.result`. See
[Spans and attributes](production.md#spans-and-attributes).

`--format otlp-genai` names skill loads and marks compacted context. A
Claude Code `Skill`, Copilot CLI `skill` or Gemini CLI `activate_skill` call
whose arguments name a skill gets `gen_ai.skill.name` and the span name
`execute_tool {tool} {skill}`, also when the call failed. A `chat` span
whose request came after a recorded compaction in the same context gets
`gen_ai.conversation.compacted` `true`; the attribute is never `false`.
`--format otlp`, `temporal` and `watch --stream-otlp` add neither. See
[Skill loads and compacted context](production.md#skill-loads-and-compacted-context).

When the session has an eval.json from [`eval run` or `eval ci`](#eval),
`--format otlp-genai` adds one `gen_ai.evaluation.result` event per saved
result to the `invoke_agent` root span, at the span's end time:
`gen_ai.evaluation.name` is the scorer, `gen_ai.evaluation.score.value` the
score, `gen_ai.evaluation.score.label` `pass` or `fail` from the saved
`passed`, and `gen_ai.evaluation.explanation` the reason, cut to 1,000
characters and left out when empty. Export never scores the session itself: a
result without a true or false `passed`, a finite number `score` and a
non-empty `scorer` is left out, and an unreadable eval.json adds no events.
With `--include-subagents` each session's results go on its own root span.
Without eval.json the payload is unchanged. `--format otlp` and `temporal` add
no evaluation events; `export --scores --backend otlp` sends the scores as
`agent_strace.eval.score` gauges. See
[Evaluation results](production.md#evaluation-results).

`--scores` sends the scores in each session's eval.json: as Langfuse scores
with `--backend langfuse` (the default), or as `agent_strace.eval.score` gauges
with a `judge` attribute with `--backend otlp`. A session with no eval.json
sends none.

`--scores`, `--metrics` and `--backend` export the latest session, the
session you name, or with `--since` the sessions of the last N days. Without
`--backend otlp` they send to Langfuse. Set the destination in the
environment, so that no key is on the command line, in your shell history or
in the process list:

| Backend | Variables | Flags that override them |
|---|---|---|
| `langfuse` (the default) | `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`, both required. `LANGFUSE_HOST` (default: `https://cloud.langfuse.com`) | `--langfuse-public-key`, `--langfuse-secret-key`, `--langfuse-host` |
| `otlp` | `OTEL_EXPORTER_OTLP_ENDPOINT`, required. `OTEL_EXPORTER_OTLP_HEADERS`, as `name=value,name=value`, for headers such as an API key | `--otlp-endpoint`, `--otlp-headers` |

Langfuse gets a POST to `/api/public/ingestion` on the host, with the two keys
as basic auth, and export prints `Langfuse: N/M sessions exported.` on
stdout. The OTLP metrics are POSTed to the endpoint with `/v1/metrics`
appended, and export prints `OTLP metrics: exported N data points for M
session(s)` on stderr. Without the
keys or the endpoint, export prints `Langfuse credentials not set. ...` or
`OTLP endpoint not set. ...` and exits 1. Export also exits 1 when a send
fails. Langfuse may answer any 2xx. It answers a batch with 207 and a result
for each item, and when it rejected any, export prints `Langfuse: rejected N
of M items for session <id>; the first: <status> <message>`. A 207 body that
is not that list counts as every item taken. Any other answer prints
`Langfuse: export failed for session <id>`. A 410, which Langfuse Cloud gives
newer projects for trace and observation items, adds Langfuse's message, cut
to one line of at most 300 characters, and the `--format otlp-genai
--endpoint` command that sends the session to its OpenTelemetry endpoint; see
[Langfuse](production.md#langfuse). A 207 that rejects an item with status
410 adds that command too. The metrics endpoint may answer any 2xx,
as for `--endpoint` below. Any other answer, a network error, or no
answer within 30 seconds prints `OTLP metrics export to scheme://host[:port]
failed: <reason>`, followed by the first 200 characters of an error body on an
indented line, as `--endpoint` prints them. See
[Behavioral metrics](production.md#behavioral-metrics).

In `--format otlp`, a failed tool call and a tool call with no result are
`tool/{tool}` spans with the same `gen_ai.*` identity as a call that returned
a result. Earlier versions named them `{tool}`. An `error` is a tool call only
when it pairs with a call or has its own `tool_name`. See
[Classic tool spans](production.md#classic-tool-spans).

In both OTLP formats, a tool span's `gen_ai.tool.call.id` is the model's ID
for the call, the `tool_use_id` that hooks and [`import`](#import) store,
such as `toolu_...`. A call with none keeps its event ID there, as earlier
versions did for every call. See
[Spans and attributes](production.md#spans-and-attributes).

In both OTLP formats, a call whose event names an earlier one in `retry_of`
has a span link to that call's span.

In both OTLP formats, each model response that [`import`](#import) read from a
Claude Code transcript with token usage is a `chat {model}` span with the
recorded model, token counts, stop reason and message ID, as well as an event
on the root span. The transcript does not record when the request started, so
the span starts at the latest earlier user prompt, tool result or imported
response of the same conversation stream, or has zero length, and carries
`agent.strace.timing=inferred`. A `<synthetic>` message, which Claude Code
writes for an API error without sending a request, gets no span. See
[Model responses imported from a transcript](production.md#model-responses-imported-from-a-transcript).

`--include-subagents` exports the session and the subagent sessions under it,
as `agent-strace tree` shows them, as one trace in one payload. Each
subagent's root span is under the span of the call that started it. It works
with `--format otlp` and `otlp-genai`, to a file or with `--endpoint`. Without
`--endpoint` it writes `--output` or `trace-<12-character session
ID>-<format>.json` and prints `OTLP payload for N sessions written to FILE`.
See [Subagents in one trace](production.md#subagents-in-one-trace).

`--format json`, `csv`, `ndjson` and `eu-ai-act` print to stdout. With
`--output FILE` they write FILE in UTF-8 instead and print one line on stderr
that names it. The file holds the same text stdout gets. `--format otlp`,
`otlp-genai` and `temporal` without `--endpoint` write the payload to
`--output` or to `trace-<12-character session ID>-<format>.json`.
`--anonymize` writes to `--output` or to
`session-<12-character session ID>-anon.json`, except with `--format ocsf`
and `atif`, which still write to stdout without `--output`. When export
cannot write its file, it prints one line such as `Error: cannot write
out.json: No such file or directory` on stderr and exits 1. `--scores`, `--metrics` and `--backend` do
not read `--output`.

`--anonymize` with the default `--format json` writes one JSON document with
`session_id`, `meta`, `anonymized` and `events`, and prints what it replaced.
`--format ocsf` and `atif` anonymize their own format. Every other format
refuses the flag, also with `--dry-run` or `--output`, before anything is
written: `--anonymize is not used with --format csv; use --format json, ocsf
or atif`. Earlier versions wrote the JSON document instead of `csv`,
`ndjson`, `otlp`, `otlp-genai`, `temporal` and `eu-ai-act`.
`--anonymize --dry-run` prints the counts only and writes nothing. Without
`--anonymize`, export refuses `--dry-run`, as listed below. Export reads the
rules from
`--anonymize-config FILE`, else from `.agent-strace/anonymize.yaml` or
`.agent-strace/anonymize.yml`, as UTF-8 with or without a byte order mark. A
FILE that is missing, cannot be read, is not UTF-8 or holds no rule with a
valid pattern stops export with one line, such as `Error: cannot read
--anonymize-config file rules.yaml: it does not exist`, and exit 1 before
anything is written. The project file may be absent. When it cannot be read
or is not UTF-8, export prints one `Warning:`
line that names it and says its custom rules were not applied, and goes on
with the built-in rules. See
[Trace anonymization](security.md#trace-anonymization) for what is replaced
and the rules file layout.

With `--anonymize` and the default `--format json`, use
[`--relative-tags FILE`](security.md#number-repeated-identifiers) to replace
matching identifiers with numbered tags within one local export. Give one
JSON file explicitly. `--dry-run` prints only match and distinct value counts.
The flag cannot be combined with another format, `--anonymize-config`,
`--endpoint`, `--scores`, `--metrics` or `--backend`. Invalid rules stop
the command before it writes the output file.

`--format json` and `ndjson` write strict JSON. A number in an event that
reads as NaN or infinity, such as `NaN` or `1e400`, is written as `null`, as
JavaScript's `JSON.stringify` writes it, and such a `duration_ms` is left out.
This holds for a session that an earlier version stored with the bare `NaN`,
`Infinity` or `-Infinity` tokens, too. `--format csv` writes a NaN or infinite
`timestamp` or `duration_ms` as `nan`, `inf` or `-inf`, and the `data` cell as
stored.

With `--endpoint URL`, `--format otlp`, `otlp-genai` and `temporal` POST the
payload to an OTLP/HTTP collector instead of writing a file. Give the
collector's base URL: export drops trailing slashes from the path and appends
`/v1/traces` unless the path already ends with it, and keeps the query string.
This is the rule `watch --stream-otlp` uses:

| `--endpoint` | Spans are POSTed to |
|---|---|
| `http://localhost:6006` (Phoenix, with `--protocol http/protobuf`) | `http://localhost:6006/v1/traces` |
| `http://localhost:4318/v1/traces` | `http://localhost:4318/v1/traces` |
| `https://cloud.langfuse.com/api/public/otel/` | `https://cloud.langfuse.com/api/public/otel/v1/traces` |
| `https://otel.example.com/ingest?team=a` | `https://otel.example.com/ingest/v1/traces?team=a` |

`--header 'NAME: VALUE'` adds a request header, such as an API key; repeat it
for more headers. It is read only with `--endpoint`. Spaces around the name
and the value are dropped. The name may contain only ASCII letters, digits and
``!#$%&'*+-.^_`|~``, the value must be printable ASCII and not empty, and no
name may be given twice, in any letter case. Export reads no variable for
these headers, so take a key from a shell variable, as in
`--header "x-honeycomb-team: $HONEYCOMB_API_KEY"`, to keep it out of your
shell history. It is still in the process list while export runs.

`--protocol http/json|http/protobuf` sets how the POST encodes the payload:
`http/json` sends it as OTLP JSON (`Content-Type: application/json`),
`http/protobuf` as OTLP protobuf (`application/x-protobuf`). Both carry the
same payload: export builds the JSON and converts it, with the standard
library only. Some collectors take only one: Phoenix's `/v1/traces` takes only
protobuf. Without the flag, export reads `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`,
then `OTEL_EXPORTER_OTLP_PROTOCOL`, as OpenTelemetry SDKs do; the first one
set wins, and with neither set export sends JSON. It works with every format
`--endpoint` takes and with `--include-subagents`. Export reads the variables
only with `--endpoint`: `--output` files and the default file are always
JSON. agent-strace has no gRPC exporter.

`--agent-id ID` puts `gen_ai.agent.id` = ID on every span: the root, every
model request and tool span, and with `--include-subagents` every subagent
span too. Use it to send spans to a backend that finds an agent's spans by
that ID, such as a Microsoft Foundry external agent registered with the same
ID (see [Azure Monitor and Microsoft Foundry](integrations.md#azure-monitor-and-microsoft-foundry)).
Without the flag, export reads `AGENT_STRACE_AGENT_ID`; an empty or blank
variable counts as unset. With neither, export emits no `gen_ai.agent.id`: it
never derives one from the session. The ID is sent exactly as given. It works
with `--format otlp`, `otlp-genai` and `temporal`, to a file or with
`--endpoint`; the agent-strace session ID stays on `session.id`. The
OpenTelemetry GenAI conventions mark `gen_ai.agent.id` as Development.

`--all`, `--since` and `--until` select sessions by start time, and for
`--format changes` and `changes-csv` changes by merge time. Only three paths read them. Every other
path exports one session and reads none of the three.

| Path | Reads | Values |
|---|---|---|
| `--scores`, `--metrics` or `--backend`, with no session ID | `--since` | The last N days, as `N` or `Nd`, such as `7`, `7d` or `0.5d`. N is ASCII digits with at most one `.` between digits. `0d` selects nothing. |
| `--format eu-ai-act --all` | `--since` and `--until` | A duration back from now, such as `7d` or `12h`, a date such as `2026-03-31`, a time such as `2026-03-31T12:00:00Z`, or Unix seconds. A date, or a time with no offset, is UTC. |
| `--format changes` or `changes-csv` | `--since` and `--until` | A date, a time, or a duration back from now as `N`, `Nd` or `Nh`, where `N` alone is days, as [`mcp-scan`](#mcp-scan) reads them. A date, or a time with no offset, is UTC, and an `--until` date covers that whole day. `--since` is required. |

`--scores`, `--metrics` and `--backend` with `--since` read every session in
the store before they send anything. When the store refuses a session or
another entry, even one outside the window, they print one line for the first
one in name order and exit 1. A corrupt `meta.json` or an unusable start time
cannot place a session in or out of the window. The line is `Error: session
<id> has a corrupt meta.json: <reason>`, `Error: cannot read session <id>:
<reason>`, such as `started_at is not a usable time`, or the store's line for
an entry that is not a session, such as `Error: unrecognized or incomplete
session directory: notes`. The store's own directories, such as `datasets` and
`.approvals`, are not sessions and are skipped. The events are not read to list
the sessions, so `--metrics` still exports a session with an unreadable line,
without `cost_usd`.

Export checks `--endpoint`, `--header`, `--protocol`, `--agent-id`, `--all`,
`--since`, `--until` and the flags that only one format reads before it reads
the session or writes anything. It refuses these with one line on stderr and
exit 1:

- `--endpoint` where it would be ignored: with any `--format` but `otlp`,
  `otlp-genai` and `temporal`, or with `--anonymize`, `--scores`, `--metrics`
  or `--backend`. The line names the flag to use instead, such as
  `--otlp-endpoint` for `--backend otlp` and `--langfuse-host` for Langfuse.
  With `--anonymize` and a format that refuses it, the line is `--endpoint is
  not used with --anonymize, which only writes a file; use --output with
  --format json, ocsf or atif`.
- An `--endpoint` that is empty, does not start with `http://` or `https://`,
  has no host or a bad port, contains spaces or control characters, or carries
  a user name or password: `invalid --endpoint value: <reason>`.
- A `--header` that breaks the rules above. The line names it by position:
  `invalid --header 2: its value is empty`.
- `--include-subagents` with any `--format` but `otlp` and `otlp-genai`, or
  with `--anonymize`, `--scores`, `--metrics` or `--backend`:
  `--include-subagents is not used with --format csv; use --format otlp or
  otlp-genai`, or the flag it is not used with.
- `--anonymize` with `--scores`, `--metrics` or `--backend`, which send the
  session as recorded: `--anonymize is not used with --backend, which sends
  the session as recorded; use --format json, ocsf or atif to write it
  anonymized`, or the flag it is not used with.
- `--anonymize` with `--format csv`, `ndjson`, `otlp`, `otlp-genai`,
  `temporal`, `eu-ai-act`, `aw-session`, `autofa`, `task`, `changes` or
  `changes-csv`, also with `--dry-run` or `--output`: `--anonymize is not used
  with --format task; use --format json, ocsf or atif`.
- `--anonymize-config` without `--anonymize`, which would export the session
  as recorded: `--anonymize-config requires --anonymize`.
- `--dry-run` without `--anonymize`, which would write or send the export:
  `--dry-run is not used with --format csv, which does not take --anonymize;
  drop it`. With `--format json`, `ocsf` or `atif` the line ends `without
  --anonymize; add --anonymize or drop --dry-run`, and with `--scores`,
  `--metrics` or `--backend` it names that flag. Export checks it after every
  other flag.
- `--label` or `--label-from` without `--format autofa`: `--label is used
  only with --format autofa`. Both together: `--label and --label-from cannot
  be used together`.
- `--commits`, `--split` or `--include-prompt` without `--format task`:
  `--split is used only with --format task`. `--format task` without
  `--commits`: `--format task needs --commits RANGE, such as
  origin/main..HEAD: ...`. `--split` without `--output`: `--split needs
  --output FILE: the grading file is written next to it`.
- `--protocol` without `--endpoint`: `--protocol is used only with --endpoint;
  OTLP files are always JSON`.
- `grpc`, from `--protocol` or a variable: `--protocol grpc is not supported:
  agent-strace sends OTLP over HTTP only; use http/protobuf or http/json`, with
  the variable's name in place of `--protocol` when it came from one. Any other
  value: `invalid --protocol value: use http/json or http/protobuf`. A line
  about a variable ends `; or pass --protocol to override it`.
- An `--agent-id` that is empty or only spaces: `invalid --agent-id value: it
  is empty`.
- `--agent-id` with any `--format` but `otlp`, `otlp-genai` and `temporal`,
  or with `--anonymize`, `--scores`, `--metrics` or `--backend`: `--agent-id is not
  used with --format csv; use --format otlp, otlp-genai or temporal`, or the
  flag it is not used with. These ignore `AGENT_STRACE_AGENT_ID`.
- `--all`, `--since` or `--until` with any `--format` but `eu-ai-act`, or
  with `--anonymize`, which export one session: `--since is not used with
  --format json, which exports one session; use --format eu-ai-act --all`.
  With `--include-subagents` the line says `one session and its subagents`. With `--anonymize` it ends `without
  --anonymize`.
- `--all` or `--until` with `--scores`, `--metrics` or `--backend`: `--all is
  not used with --metrics; use --since Nd for the last N days`. The line names
  the flags given. With a session ID, `--since` too: `--since is not used with
  --metrics and a session ID; drop the session ID for the last N days`.
- A `--since` with `--scores`, `--metrics` or `--backend` that is not `N` or
  `Nd`, such as `12h`, a date, `7dd`, `-1`, `nan`, `inf` or an empty value:
  `invalid --since value: with --metrics, use a number of days as N or Nd, such
  as 7d`.
- `--since` or `--until` with `--format eu-ai-act` and no `--all`: `--since is
  not used with --format eu-ai-act without --all; add --all to export the
  sessions in the window`. With a session ID, the line says `add --all and drop
  the session ID`.
- A session ID with `--format eu-ai-act --all`: `a session ID is not used with
  --format eu-ai-act --all; drop it to export the sessions in the window, or
  drop --all to export that session`.
- A `--since` or `--until` with `--format eu-ai-act --all` that is not a
  duration, a date, a time or Unix seconds, or that is not a finite time, such
  as `garbage`, an empty value, `2026-01-01Z`, `2026-W01-1`, `nan` or `1e400`:
  `invalid --since value: with --format eu-ai-act --all, use a duration such as
  7d or 12h, a date such as 2026-03-31, a time such as 2026-03-31T12:00:00Z, or
  Unix seconds`.
  With `--format changes`, Unix seconds are refused too, and the line names the
  forms it takes.
- `--change-records`, `--sample` or `--seed` without `--format changes` or
  `changes-csv`: `--sample is used only with --format changes or changes-csv`. And
  with one of them, a session ID, `--all`, `--scores`, `--metrics`, `--backend`,
  `--anonymize`, `--dry-run`, a missing `--since`, or `--seed` without
  `--sample`, such as `--dry-run is not used with --format changes, which does
  not take --anonymize; drop it`. Neither `--anonymize` nor
  `--anonymize-config` applies to these formats: `--anonymize-config` alone
  gets `--anonymize-config requires --anonymize`, and with `--anonymize` the
  line is `--anonymize is not used with --format changes; use --format json,
  ocsf or atif`. A `--sample` below 1
  gets `invalid --sample value: use a number of pull requests from 1`, and a
  `--seed` that is empty, over 100 characters or not printable gets `invalid
  --seed value: use 1 to 100 printable characters`.

The lines never repeat the URL or a header, which can carry a token. They never
repeat a `--since` or `--until` value either.

The POST does not follow redirects, so pass the final URL. Any 2xx answer is
success: export prints `Exported N events to scheme://host[:port] (HTTP code)`
and exits 0. Any other answer, a network error, or no answer within 30 seconds
prints `OTLP export to scheme://host[:port] failed: <reason>` and exits 1. The
collector or a proxy writes the reason, so each unprintable character in it
shows as its escape, such as `\x1b`. When the collector sent an error body,
its first 200 characters follow on a second, indented line, with each line
break, ESC or other unprintable character replaced by a space, so the rest of
an escape code, such as `[31m`, still shows. These lines name only the URL's
`scheme://host[:port]`, never its path, query or user info, or a header value.
When the answer is 415 Unsupported Media Type, a last indented line names the
other encoding, such as `This collector does not accept OTLP JSON; send
protobuf with --protocol http/protobuf`.

When export cannot convert the session, `--format otlp` and `otlp-genai` print
`OTLP export failed: <reason>` and `temporal` prints
`Temporal export failed: <reason>`. Export then exits 1 without writing a file
or sending anything, with or without `--endpoint`.

`--format otlp` and `otlp-genai` emit `gen_ai.conversation.id` with the
agent's own session ID when the session has one (hook payloads that carry
`session_id`, Claude JSONL `import`), so exports join with native Copilot CLI
and Claude Code telemetry. See
[production.md](production.md#joining-with-native-agent-telemetry).

The GenAI payload preserves provider, model, tools, span parenting, exceptions,
token counts, recorded cost, redaction state, persisted provenance, and
observed structural evidence gaps. It does not reconstruct redacted values,
estimate missing cost, include provider capture-matrix blind spots, or replace
source NDJSON hash-chain verification. See
[OpenInference compatibility](production.md#openinference-compatibility).

The OTLP formats and `--backend langfuse` export each model request's whole
input, output and prompt cache read and write token counts. `otlp-genai` also
exports the recorded reasoning output tokens. See
[Token usage and prompt caching](production.md#token-usage-and-prompt-caching).

`--format temporal` emits OTLP/HTTP JSON using the upstream W3C trace ID and
Temporal activity parent span previously captured by `watch`. It can be written
to a file or sent directly with `--endpoint`. See
[Temporal workflows](integrations.md#temporal-workflows).

`--format eu-ai-act` writes a structured JSON package with Article 12 logging
evidence, Article 13 transparency documentation, hash-chain integrity metadata,
and event-level line hashes for `agent-strace verify --from-export`. See
[EU AI Act export package](#eu-ai-act-export-package).

With `--all`, the eu-ai-act export reads every session in the store and keeps
those that started within `--since` and `--until`. It refuses when the store
refuses to read any session in it, even one outside that window, so the package
never leaves out a session. See
[Sessions with mismatched or unreadable events](#sessions-with-mismatched-or-unreadable-events).

With `--all`, `--since` and `--until` take these values. Each reads the same
way on every host and every Python:

- A duration back from now, as `Nd` or `Nh`, such as `7d`, `0.5d` or `12h`.
- Unix seconds, such as `1767225600`. A value of only digits is Unix seconds,
  so `20260101` is not a date.
- A date, as `YYYY-MM-DD`, such as `2026-03-31`, is a UTC day. A `--since`
  date starts at 00:00 UTC. A `--until` date covers the whole UTC day.
  `--until 2026-03-31` keeps a session that started at 23:59:59.5 UTC on March
  31, and leaves out one that started at 00:00 UTC on April 1.
  `--since 2026-01-01 --until 2026-03-31` keeps the sessions that started in
  the first quarter of 2026 in UTC, March 31 included.
- A time: a date, then `T`, `t` or a space, then `HH`, `HH:MM`, `HH:MM:SS` or
  `HH:MM:SS.F`, where F is one or more digits. Digits past the sixth are
  dropped. A time can end in `Z`, `z`, `+HH:MM` or `-HH:MM`. A time with no
  offset is UTC. A `--until` time keeps a session that started at that
  instant.

A date or a time takes ASCII digits only. Offset minutes must be under 60, and
the offset under 24 hours. A date with no time cannot take `Z` or an offset.
Export refuses every other form, such as `2026-01-01Z`, a week date such as
`2026-W01-1`, a basic form such as `20260101T00`, an offset such as `+0000`,
`+00` or `+05:30:15`, a comma before the fraction, hour 24, second 60 and a
separator other than `T`, `t` or a space.

The eu-ai-act export also refuses to export a session whose `started_at`, or
`ended_at` when set, is not a Unix time in seconds. It prints one `Error:` line
on stderr and exits 1. It prints no package and writes no file. For one
session, the line is `Error: session started_at must be a Unix time in seconds`,
or the same message for `ended_at`. With `--all`, the line names the session,
as in `Error: session <session-id> ended_at must be a Unix time in seconds`.
`--all` refuses a bad `started_at` first, when it lists the store, even for a
session outside the window. That line is
`Error: cannot read session <session-id>: started_at is not a usable time`.

### `inspect`
```
agent-strace inspect <session-id> [--event ID]
```
Dump the full session as one JSON object: `session`, the fields of
`meta.json`, and `events`. With `--event`, read just
one event by exact ID. Missing or duplicate IDs fail. The event can include
sensitive text. Use this locally on a trusted terminal.

### `tree`
```
agent-strace tree [session-id] [--format text|json]
```
Show the parent/child session hierarchy for a root session, including per-node cost, tool calls, status, and duration. Parent links come from `record --parent`, `AGENT_STRACE_PARENT_SESSION`, A2A trace propagation, imported trace metadata, or GitHub Copilot CLI's `subagentStart`/`subagentStop` hooks, which link `task` subagent sessions to their parent. Copilot sessions captured before those hooks were registered stay unlinked; see the [capture matrix](capture-matrix.md#github-copilot-cli). Codex subagents run inside the parent session, so they are listed under it as `subagent <agent_type> <short agent_id>  N tools` lines, and `--format json` adds a `subagents` list to that node.

### `annotate`
```
agent-strace annotate [session-id] [--event ID] [--at OFFSET] [--note TEXT] [--label LABEL]
                      [--author NAME] [--shareable] [--list] [--delete ANNOTATION_ID]
                      [--filter-label LABEL] [--filter-author AUTHOR] [--since Nd]
                      [--export-format json]
```
Add notes, labels, and bookmarks to session events. Annotations are private to
the local trace by default. Use `--shareable` to allow an annotation to appear
in a privacy-minimized evidence packet. Full-content packets include all
annotations. The default session is the latest. A new annotation needs
`--note`, `--label` or both; without either, `annotate` prints
`Provide --note and/or --label.` and exits 1.

Annotations are stored in `annotations.jsonl` in the session directory, one
JSON object per line. If another tool writes that file, only
`"shareable": true` marks an annotation shareable. Any other value, such as
`1` or `"true"`, keeps it private. Commands that read annotations skip a line
that is not a JSON object or is not valid UTF-8. They also skip a line with a
field of the wrong type, such as a `note` that is not a string. `--delete`
still removes such a line by its `annotation_id`.

| Flag | Description |
|---|---|
| `--event ID` | Event ID to annotate |
| `--at OFFSET` | Time offset from the first event (e.g. `2m14s`, `134s`, `1:30`). The annotation goes on the event nearest to it. Ignored with `--event` |
| `--note TEXT` | Text note to attach |
| `--label LABEL` | Label chip, any text. `root-cause`, `decision`, `retry`, `fix` and `question` have their own colour in shared HTML; other labels are grey |
| `--author NAME` | Author name or email |
| `--shareable` | Allow the annotation to appear in privacy-minimized evidence packets |
| `--list` | List all annotations for the session |
| `--delete ID` | Delete an annotation by ID |
| `--filter-label LABEL` | Filter `--list` by label |
| `--filter-author AUTHOR` | Filter `--list` by author |
| `--since Nd` | Filter `--list` to annotations created in the last N whole days, such as `7d`; any other form exits 1 |
| `--export-format json` | Output `--list` as JSON instead of terminal text |

### `validate`
```
agent-strace validate [TARGET] [--format text|json] [--allow-active]
                       [--replay-baseline FILE]
agent-strace validate --corpus [--format text|json]
```
Validate a session ID, session prefix, or session directory against the public
[`meta.json` and event schemas](trace-schema.md), relationship rules, ordering
policy, summary consistency, and hash-chain states. The default target is the
latest session. Validation is read-only and exits `0` only for a conformant
`valid` report. The path to the session may pass through root-owned operating
system links such as `/tmp` on macOS. Other symlinks on it are refused; see
[Symlinked parent directories](#symlinked-parent-directories).

| Flag | Description |
|---|---|
| `--format text\|json` | Human-readable result or the versioned validation report |
| `--allow-active` | Treat requests in the open span as in flight; requests followed by a recorded session end still require outcomes |
| `--replay-baseline FILE` | Compare tool-call behavior with an existing regression fixture; symbolic links are rejected, and a symlink in a parent directory must be [root-owned](#symlinked-parent-directories) |
| `--corpus` | Validate all packaged [Agent Evidence Corpus](agent-evidence-corpus.md) cases and exact expected labels |

The validator distinguishes missing usage from explicit zero usage. It accepts
legacy records that omit event `session_id` and hash links, but it does not
silently repair them. See [Public trace schema](trace-schema.md) for all rules,
status meanings, and compatibility decisions.

Each event line must be strict JSON. Earlier versions wrote a NaN or infinite
number in an event as the bare token `NaN`, `Infinity` or `-Infinity`. These
tokens are not JSON, so `validate` reports such a line as
`event_schema_invalid`. Current versions write the number as `null` and leave
out a NaN or infinite `duration_ms`, so new event lines do not hold the
tokens. A session that an earlier version recorded is not rewritten, so its
lines are still flagged.

A session continued by `resume` or `compact` is `incomplete` until its final
span has an end marker. An earlier end, cumulative duration, or successful
tool result does not fill the missing boundary. `--allow-active` does not
make that session `complete`.

### `backfill-meta`
```
agent-strace backfill-meta [--apply] [--agent-name NAME] [--format text|json]
```
Write `meta.json` for session directories that have `events.ndjson` but no
metadata. Stores captured before the subagent capture fix contain many of
these: GitHub Copilot CLI subagents (the `task` tool) fired prompt, tool and
stop hooks but never `sessionStart`. `list`, `skills` and the other readers
that list sessions skip those directories, and `tenant report`, `tenant export`,
`tenant delete` and `org-report` stop with "unrecognized or incomplete session
directory" while any of them exist.

`backfill-meta` does not link those sessions to their parent; only the
Copilot `subagentStart`/`subagentStop` hooks do, as sessions are captured.

The command scans the flat store and every `workspaces/<id>/` store. It is a
dry run unless `--apply` is given.

| Flag | Description |
|---|---|
| `--apply` | Write the metadata. Without it nothing is written |
| `--agent-name NAME` | Agent name when the events do not identify one (default: `agent-cli`, the hooks' default) |
| `--format text\|json` | Output format (default: `text`) |

Metadata is derived from the events, with the same field meaning as the
hook-written metadata:

| Field | Value |
|---|---|
| `started_at` / `ended_at` | Earliest and latest event timestamps |
| `total_duration_ms` | `ended_at - started_at` |
| `tool_calls` / `errors` / `llm_requests` | Count of `tool_call` events, of `error` events plus [failed model requests](production.md#session-error-counts), and of `llm_request` events |
| `agent_name` | From a hook `session_start` mode or a hook `stop` response provider; otherwise `--agent-name`; otherwise `agent-cli` |
| `command` | `"<agent_name> (backfilled)"`, distinct from captured metadata and from hook metadata marked `(no session-start)` |
| `tenant_id` | The single string tenant ID on the events, or empty. `AGENT_STRACE_TENANT_ID` is ignored |
| `workspace_id` | The workspace store the directory is in |
| `attribution` | Empty: the current user and git state do not describe the original capture |
| `conversation_id` | Empty: the events do not carry the agent's full session ID, so the export omits `gen_ai.conversation.id` |

Safety:

- `events.ndjson` is only read, so the hash chain checked by `verify` is unchanged.
- `meta.json` is created exclusively and never replaces an existing file, even one that appears during the run.
- Writes hold the store write lock used by every other writer.
- Symlinked entries and workspaces are reported and never followed. Invalid
  session IDs, empty or unparseable event streams, and events naming another
  session are reported and skipped. A stream is unparseable when a line:
  - is not a valid event, or nests more than 128 levels
  - has no `timestamp`
  - has a `timestamp` that is not a Unix time in seconds, such as a negative
    number, a time in milliseconds or a time after 9999-12-30T00:00:00Z (on
    Windows the limit can be lower, near the end of the year 3000)
  - has an `event_id` or `parent_id` that is not a string
  - has no `event_id`, or an empty one
- Sessions covered by a tenant erasure tombstone, or named by a pending tenant
  delete or tag journal, are skipped so erased data is never resurrected. An
  unreadable erasure audit or journal blocks the whole store.
- Event streams with more than one tenant ID, and parents whose child sessions
  belong to another tenant, are skipped. A child session whose `meta.json`
  holds a `tenant_id` that is not a string counts as another tenant, so its
  parent is skipped as `cross_tenant_child`.
- A present `tenant_id` that is not a string is reported as `invalid_tenant`;
  missing or empty tenant IDs remain untagged.
- Directories with `identity.json` are skipped: the signature covers metadata
  fields that cannot be rebuilt.

Backfilled sessions keep their original timestamps, so retention age limits
apply to them as soon as they are visible. Run `agent-strace retention status`
after `--apply` and before the next `retention clean`.

Exit status is 1 when a store cannot be scanned or a write fails, otherwise 0.

---

<a id="labs-commands"></a>

## Labs

Experimental and specialist commands outside the review job, grouped as `agent-strace labs` lists them. They keep their names, flags, output and exit codes. See [labs.md](labs.md).

---

## Labs: Capture without hooks

### `record`
```
agent-strace record [--name NAME] [--parent SESSION] [--no-redact] [--verbose] [--quiet] -- <command>
```
Capture an MCP stdio server session. Wraps `<command>` as a transparent proxy.

Tracing never stops the relay. A field with an unexpected JSON type is traced as if it were missing. A response with any `error` but null, even `0`, `""` or `{}`, is traced as an `error` event. If that `error` is not an object, the event has no code. A tool result is traced as a `tool_result` event. Its `content_types` lists the `type` of each content item. Its `content_preview` joins the non-empty `text` values of the content items with a newline, and is cut at 200 characters. A result with `isError: true` is stored with `is_error: true`, also when it has no content. An MCP `resources/read` response (`contents` array) is traced as a `tool_result` event with a `read` metadata object (`url`, plus `bytes` and `sha256` for text items; `sha256` is omitted for sensitive URIs or redacted text, `bytes` and `sha256` are omitted for `blob`-only items, and no `content_preview` is recorded). A result that did not fail and has neither `content` nor `contents` is not traced. A JSON-RPC batch is traced one message at a time, on one line or in a `Content-Length` frame. If the proxy cannot trace a message, for example JSON nested more than 128 levels deep or a full disk, it forwards the message anyway, records no event for it and prints a note to stderr. The note names only the exception type:

```
agent-strace: could not trace a message (ValueError). It was still forwarded.
```

`record` forwards the bytes it reads unchanged in both directions, in the framing they came in: a line, or a `Content-Length` frame with its headers. That includes blank lines, carriage returns and lines that are not JSON. A line or body it cannot parse as JSON is still forwarded and gets the note shown above. A blank line gets no note.

When the agent closes its side of stdin, `record` closes the server's stdin, so the server sees the end of input. Everything the server writes before it exits reaches the agent and the trace before the session ends, and `record` exits with the server's exit code. If the agent stops reading the server's output, `record` stops the server. On SIGTERM or SIGINT, `record` stops the server too and exits with 128 plus the signal number (143 or 130). This holds from the moment the session is created: a signal that comes before the server starts ends the session, and the server is not started. Each of these ends the session with a `session_end` event and an end time.

Stopping the server also stops the processes it started, and when the server exits by itself `record` stops any process it left running before the session ends. On Windows this covers every process: the server runs in a job object that kills every process in it when the job is closed, including when `record` itself is killed. If the server cannot be put in a job object, it is not run, and `record` reports that it could not start the server. On POSIX it is best effort. The server runs in its own process group and session, and `record` sends SIGTERM to the group and to every other process it found, waits up to 5 seconds, then kills what is left. It finds a process in three ways: it descends from the server or from a process found earlier, it is in the server's process group, or its environment holds the random token `record` puts in `AGENT_STRACE_RECORD_TREE` for the server. The token is looked for even after the server exits; the process group only while the server's PID still has the start time it had. `record` reads the process table every second while the server runs, so a process seen once is still found after it leaves its parent. Each process is kept with its start time, and a process whose PID now has another start time, the server included, is never signalled. A process that leaves the server's process group, leaves its parent and clears its environment, all within a second of starting, is not found and keeps running. On macOS, `record` can only read the environment of processes run by the same user. `record` leaves the server unreaped after it exits until the rest are stopped, so its PID and process group name no other process. It uses `os.waitid` for this, or a kqueue on macOS with Python before 3.13. If the server exits before the kqueue watches it, or there is neither, the server is reaped when it exits and its process group is no longer signalled; the processes found the other two ways still are. If `record` is started with SIGCHLD ignored, it sets SIGCHLD back to the default while it runs, so the server starts with the default too. If something else reaps the server first, its exit code is lost and `record` exits 255.

If the server's output is not all relayed 5 seconds after the server exits, because a process the server started still holds it open or the agent is not reading it, `record` stops those processes the same way. It records an `error` event and sets `output_truncated` in `session_end`, and prints `agent-strace: server output was cut short: ...` if stderr takes it.

`session_end` is always the last event, and its counts match the events recorded before it. A message the agent sends while the session is ending is still relayed to the server, but not recorded. No write to the agent's stdout or stderr starts or finishes after it, including the lines `record` prints itself. A message from the server is recorded before it is relayed. If the agent does not take a write within 5 more seconds, `record` cancels that write and waits until it has ended. It then records an `error` event naming the stream and sets `output_truncated` in `session_end`. The part not yet written is never written, and nothing more is written to that stream. Lines `record` prints itself, such as `--verbose` events and the closing summary, are best effort: they still go to stderr if only stdout was cancelled, and a cancelled one is recorded the same way. The `error` events and `output_truncated` are the record of what the agent did not get. A message recorded just before its write was cancelled stays in the trace, so the trace can hold a message the agent did not get in full; `output_truncated` marks that case.

With no command after `--`, `record` prints `agent-strace: record needs a server command, as in: record -- <command>`, exits 2 and creates no session. If the server cannot start, `record` prints `agent-strace: could not start the MCP server: <reason>`, records an `error` event and ends the session. It exits 127 when the command is not found, 126 when it cannot be run and 1 otherwise. If the `--parent` session is deleted while `record` runs, the link is dropped at the end, with a note on stderr, so the end time is still saved.

| Flag | Description |
|---|---|
| `--name NAME` | Label for the session |
| `--parent SESSION` | Link this session as a child of a parent session |
| `--redact` | Strip secrets before writing to disk; kept for compatibility because this is now the default |
| `--no-redact` | Disable automatic secret redaction |
| `--verbose`, `-v` | Print each event to stderr as it is recorded |
| `--quiet`, `-q` | Print no start lines and no closing summary. Errors and the notes about messages that could not be traced still go to stderr |

`AGENT_STRACE_PARENT_SESSION` can also be set by orchestrators that spawn child agents. When `--parent` or `AGENT_STRACE_PARENT_SESSION` names no session, `record` prints `Parent session not found: <value>`, exits 1 and creates no session.

### `record-http`
```
agent-strace record-http --url URL [--port N] [--name NAME] [--parent SESSION]
                         [--ca-file FILE] [--allow-host NAME] [--max-body-bytes N]
                         [--no-redact]
```
Capture an MCP server session over HTTP. Works with Streamable HTTP servers and with legacy SSE servers. Listens on `--port` (default: 5100) and proxies to `--url`.

Pass the server's endpoint URL as `--url`, such as `http://127.0.0.1:8000/mcp` or `https://mcp.example.com/sse`, and point the client at the proxy root, such as `http://127.0.0.1:5100`. A request for the root goes to the `--url` path. A request for any other path goes to the same path on the server, such as the message path a legacy SSE server gives the client. A query in `--url`, such as an API key, is sent with every request, before the client's own query.

The trace saves `--url` as given, and redaction removes a key in it only if the key matches a [detected pattern](security.md#secret-redaction). To keep a key out of the trace, send it from the client, in its `Authorization` header or in its URL query. The proxy forwards both and records neither.

The proxy forwards `GET`, `POST` and `DELETE`. Of the client's headers it forwards only `Authorization`, `Accept`, `Content-Type`, `Mcp-Session-Id`, `Mcp-Protocol-Version` and `Last-Event-ID`, so a server that needs another header, such as `X-API-Key`, can't be reached through it. When the server answers with an event stream, each event reaches the client as it arrives, so progress and server requests such as elicitation are not held back. Each event's data is traced as a JSON-RPC message or batch, read by the event stream rules of the HTML standard: `data:` lines with or without a space after the colon, several `data:` lines joined with a newline, CRLF, LF or CR line endings, and the event ends at a blank line.

A request body, JSON reply or event that holds a JSON-RPC batch is forwarded unchanged. Each message in the batch is traced as if it came alone, so a tool call in a batch still links to its result. Tool results are traced as in [`record`](#record), with the same preview and `is_error` flag. Tracing never stops or changes forwarding. A message the proxy cannot trace is handled as in `record`: it reaches the other side as it arrived, and stderr gets the same note.

Requests are handled concurrently, so an open stream does not block other requests. On Ctrl-C the proxy closes open streams, including TLS handshakes still in progress, waits up to 5 seconds for in-flight requests, then records the session end.

For an `https://` URL the proxy verifies the server certificate and host name with the system CA store, sends the URL host as SNI (none for an IP address) and in the `Host` header. To trust a private CA, pass `--ca-file` with its PEM file. The bundle replaces the system CA store, so include any public CAs the upstream also needs. Setting `SSL_CERT_FILE` to the PEM file also works; it replaces OpenSSL's default CA file for the whole process. There is no flag to turn verification off. A TLS failure, such as an untrusted certificate or a host name mismatch, returns 502 to the agent and records an `error` event.

To refuse requests from web pages, the proxy answers 421 to a `Host` that is not `localhost`, an IP address or an `--allow-host` name, and 403 to an `Origin` that is not a page on `localhost`, a loopback address or an `--allow-host` name. It neither traces nor forwards these requests. If a client gets 421 because it connects by another name, such as `host.docker.internal` or a tunnel name, restart `record-http` with `--allow-host NAME` for that name.

The proxy reads a `POST` body by the same rules as the [collector](server.md#request-body-limit), and decides from the headers before it reads any of the body. A `Content-Length` over `--max-body-bytes` (default: 16777216, which is 16 MiB) gets 413. A `POST` without `Content-Length`, or with `Transfer-Encoding` such as `chunked`, gets 411, and a `Content-Length` that is not decimal digits, or more than one `Content-Length` header, gets 400. A body that ends before `Content-Length` bytes arrive gets 400. The proxy closes the connection after each of these replies, prints a line on stderr, and neither traces nor forwards the request. Each reply, like the 421 and 403, is a JSON-RPC error with `"id": null` and code `-32600`, and its message is the collector's, with "this proxy" in the 413. The `Host` and `Origin` checks come first. A client that sends a larger body anyway gets 413, or a reset connection when the proxy closes it while the client is still sending. A body the proxy accepts is forwarded unchanged. Requests are handled concurrently, so the limit holds for each request, not for all of them together. While the proxy traces a request, it holds about three times the body in memory: with the default limit, one 16 MiB request takes about 48 MiB and 20 at once about 700 MiB, so size the limit with that in mind. `AGENT_STRACE_MAX_BODY_BYTES` sets the collector's limit, not this one.

Each read and each write on the client's connection waits at most 60 seconds. A request that stops arriving for that long while the client keeps the connection open, such as a body short of its `Content-Length`, is dropped without a reply, and nothing is traced or forwarded. A client that stops reading a reply or an event stream is dropped once a write to it has waited that long, and the session records an `error` event. The proxy waits for the server without a limit, so a slow tool call, or an event stream that is quiet between events, is never cut.

A `tracestate` header from the calling agent links this session as its child only when the caller's session is in the same trace store, and is ignored otherwise. If the parent session is gone when the proxy stops, the session is saved without the link and stderr says so. A linked session's depth is one more than its parent's, and a session linked later moves the sessions below it down with it. When the proxy stops it saves only its own counters and end time, so a link another proxy wrote to this session while it ran is kept.

`--parent` and `AGENT_STRACE_PARENT_SESSION` work as in `record`. When either names no session, `record-http` prints `Parent session not found: <value>` and exits 1. It creates no session and starts no proxy.

| Flag | Default | Description |
|---|---|---|
| `--url URL` | required | The MCP server's endpoint URL (`http://` or `https://`), such as `http://127.0.0.1:8000/mcp` |
| `--port N` | `5100` | Local proxy port |
| `--name NAME` | none | Label for the session |
| `--parent SESSION` | none | Link this session as a child of a parent session |
| `--ca-file FILE` | system CA store | Trust a custom CA bundle for the HTTPS upstream. Replaces the system CA store. Requires an `https://` URL; a missing or unreadable file, or a file with no certificate, exits with code 2 before a session is created |
| `--allow-host NAME` | none | Also accept requests whose `Host` is `NAME`, on any port, and requests from pages on `NAME`. Repeatable. For a client that connects by another name, such as `host.docker.internal` or a tunnel. Exact match, no wildcards |
| `--max-body-bytes N` | `16777216` (16 MiB) | Largest `POST` body the proxy reads, in bytes: a whole number above 0. A larger `Content-Length` gets 413 before any of the body is read |
| `--redact` | on | Strip secrets before writing to disk; kept for compatibility because this is now the default |
| `--no-redact` | off | Disable automatic secret redaction |
| `--verbose` | off | Print events to stderr during recording |
| `--quiet` | off | Suppress all output except errors |

### `auto`
```
agent-strace auto [--framework NAME] [--detect] -- <command>
```
Run a command with every Python interpreter it starts auto-instrumented: `python script.py`, `python -m module`, and console or shebang scripts that run Python. Exits with the command's exit code, or 128 plus the signal number when a signal killed the command. How it works and its limits: [integrations.md](integrations.md#how-agent-strace-auto-works).

| Flag | Description |
|---|---|
| `--framework NAME`, `-f NAME` | Framework to instrument, or a comma-separated list: `openai-agents`, `langchain`, `langgraph`, `litellm`, `anthropic`, `openai`, `strands`, `crewai` |
| `--detect` | Instrument every installed framework (the default when `--framework` is not given) |

Events go to `$AGENT_TRACE_DIR` or `.agent-traces`. Use the global `--trace-dir` (`agent-strace --trace-dir DIR auto -- <command>`) to choose the store.

On Linux and macOS the command runs in a process group of its own. SIGTERM, SIGINT and SIGHUP sent to `agent-strace auto`, by PID or to its process group, are passed on to the command's whole process group once. agent-strace then waits until every process in that group has exited, deletes its temporary directory and exits 143, 130 or 129 (128 plus the signal number). A signal agent-strace was started with ignored, for example SIGHUP under `nohup`, stays ignored. A signal that arrives before the command starts stops agent-strace without starting it.

When agent-strace runs in the foreground of a terminal, it hands the terminal to the command's process group, as a shell does for a job. Ctrl-C and Ctrl-\ then go to the command alone, and agent-strace exits with the command's code. If Ctrl-C or Ctrl-\ kills the command, agent-strace takes the terminal back, deletes its temporary directory and sends the same signal to its own process group, so a shell script or loop that runs `agent-strace auto` stops as it would if the command had run without agent-strace. agent-strace then dies of the signal, unless it was started with the signal ignored or with a handler of its own. A command that handles Ctrl-C and exits, or that sends SIGINT or SIGQUIT to itself, does not stop the script; a small helper process in the command's group tells these cases apart from a key press. When Ctrl-Z stops the command, agent-strace takes the terminal back and stops too; `fg` and `bg` resume both.

Limits: a process that leaves the command's process group (with `setsid` or `setpgid`, as daemons do) is not signalled or waited for. SIGKILL sent to agent-strace or to its process group does not reach the command. After a normal exit, agent-strace does not wait for background processes the command left running.

---

## Labs: Session analysis

### `stats`
```
agent-strace stats [session-id] [--include-subagents]
```
Tool call frequency and timing. When a Codex subagent made tool calls in the session, a Subagent Tool Calls section counts them per subagent. `--include-subagents` rolls up across the full subagent tree.

The Errors section lists `error` events and [failed model requests](production.md#session-error-counts) (`model request failed: <message>`), each failed request once. A cancelled request is not listed.

### `timeline`
```
agent-strace timeline [session-id] [--format text|json] [--model MODEL]
```
Structured phase-by-phase view with tool calls, errors, retries, and cost per phase.
A tool result marks the call its `parent_id` names as ok or failed. A result
without a usable `parent_id` marks the newest call in the phase that has no
result or error yet.

A failed model request is a failed `LLM response failed` entry that fails its
phase and counts toward the session's errors, once even when an `error` event
is also linked to it. A cancelled request is marked `⊘` (`cancelled` in JSON)
and is not counted as an error. See [failed model requests](production.md#session-error-counts).

When the session's `started_at` is not a usable time, the timeline counts from
the first event, and the header and the JSON `started_at` show that event's
time. See [`list`](#list).

| Flag | Default | Description |
|---|---|---|
| `--format` | `text` | `text` or `json` |
| `--model` | `sonnet` | Pricing model: `sonnet`, `opus`, `haiku`, `gpt4`, `gpt4o` |

### `diff`
```
agent-strace diff <session-a> <session-b> [--semantic] [--compare] [--eval-config FILE]
```
Compare two sessions structurally.

Phases are numbered from 1 in each session. The output names the first phase where the sessions differ, lists each phase that appears in only one session, and shows both phase numbers when a matched phase sits at a different place in each session (`Phase 3 in A, 4 in B`).

| Flag | Description |
|---|---|
| `--semantic` | Compare by outcome, not event order |
| `--compare` | Side-by-side table with verdict (cost, duration, tools, errors) |
| `--eval-config FILE` | With `--semantic`, compare scores from this eval config's `scorers` (default: `.agent-evals.yaml`; skipped if missing) |

### `why`
```
agent-strace why [session-id] <event-number>
```
Trace the causal chain backwards from event `#N`. Run `replay` first to see event numbers.

### `compare`
```
agent-strace compare <session-id-a> <session-id-b> [--format text|json]
agent-strace compare --tag TAG [--last N] [--format text|json]
agent-strace compare <session-id> --rerun [--model MODEL]
```
Regression report with verdict. The first session is the baseline and the second is the candidate.

| Flag | Description |
|---|---|
| `--tag TAG` | Compare the two newest sessions whose name or command contains TAG, ignoring case. The older one is the baseline. Fewer than 2 matches exits 1. |
| `--last N` | With `--tag`, take the N newest matches (default: `2`). Only the two newest are compared, so an N above 2 changes nothing, and an N of 0 or 1 always exits 1. |
| `--rerun` | Takes one session ID. Prints that session's first recorded user prompt to stderr, says the rerun is not automated yet, and exits 1. It does not run the agent or compare sessions. A session with no recorded prompt also exits 1. |
| `--model MODEL` | Accepted for `--rerun`, but not used yet, so it has no effect. |
| `--format text\|json` | Output format (default: `text`) |

### `lint`
```
agent-strace lint [session-id] [--all] [--since DURATION] [--strict] [--format text|json]
                  [--config FILE]
```
Flag bad behavior patterns: tool loops, reasoning spirals, budget proximity,
context saturation, redundant reads, error-retry loops, no-output sessions,
post-compaction regressions, test runs whose exit code a pipe masks, and pass
claims made from such an exit code without reading the output (see
[masked test exit codes](#masked-test-exit-codes)). The
`post-compaction-regression` rule warns when re-reading, exploration, context
saturation, or other lint findings increase after a detected compaction.

`--strict` exits 1 on any WARN or ERROR. Configure rules in
`.agent-strace-lint.json` in the current directory, or in the file
`--config FILE` names. Its settings are merged over the defaults. If the file
cannot be read or is not a JSON object, `lint` prints
`[lint] Warning: could not load config FILE: <reason>` on stderr and runs the
rules with their defaults.

`--since DURATION`, such as `7d` or `24h` (also `m` and `s`), or an ISO date or
time, limits `--all` to the sessions that started since then. A date, or a time
with no zone, is UTC. An empty value is ignored, and any other value prints one
`Error:` line on stderr and exits 1. Without `--all` it has no effect.

`tool-loop` fires when one agent calls the same tool with the same arguments
`threshold` (default 5) or more times in a row. `Read` calls of different files
do not count as a loop. The results and errors of those calls do not end the
run; any other event of that agent does. Each subagent, by its `agent_id`, has
its own run. Earlier versions also ended a run at each result.

To compare only the `tool_name`, so that 5 `Read` calls of different files count
too, use `{"tool-loop": {"match": "name"}}`. The default is `"arguments"`.

Some sessions have a model response before every call, which still ends the run:
those recorded by the Codex and OpenCode hooks, and imported Claude Code
transcripts. `tool-loop` does not fire for them.

To change the threshold or turn the rule off, use
`{"tool-loop": {"threshold": 10}}` or `{"tool-loop": {"enabled": false}}` in
`.agent-strace-lint.json`.

`budget-proximity` compares the session's `agent-strace cost` total, at the
default model, with the `budget_dollars` or `max_cost_dollars` in its
`session_start` event, and fires at `threshold` (default 0.90) of the budget.
Earlier versions estimated the cost from the size of prompts, model requests
and responses at $9 per million tokens.

`context-saturation` fires once, at the first model event (`llm_request`,
`llm_response` or `assistant_response`) whose input tokens reach `threshold`
(default 0.80) of the model's context limit. It reads the tokens as
[`token-budget`](#token-budget) does, except that a count too large for a float
reads as missing, as a count of 0 does. The limit is the one the event records
in `context_window`, `context_window_tokens` or `max_context_tokens`, or else
the limit of the event's model, found as for [`token-budget`](#token-budget).
So `gpt-5` gets 272,000, its maximum input, not its 400,000 context window. A
model with no known limit uses 200,000 tokens. When no model event records
input tokens, the rule estimates them: it adds up the JSON size of each user
prompt and `llm_request`, four characters to a token, and fires at the first
one where the sum reaches `threshold`. The limit is then that of the first
model event that names a model or records a limit, and the finding shows the
tokens with `~`. Earlier versions always used the estimate, against 200,000
tokens.

`no-output` warns when a finished session has no `file_write` event and no
call of a tool that writes files, such as `Write`, `Edit`, `MultiEdit`,
`NotebookEdit`, `write_file`, `edit_file`, `create_file`, `create`, `replace`,
`delete_file`, `apply_patch`, `patch`, or a text editor command other than
`view`. Names match in any letter case. They also count after an MCP prefix
such as `mcp__filesystem__`, except `Write`, `Edit`, `create`, `insert`,
`replace` and `patch`. A patch whose result says it failed or was declined wrote nothing.
Nor did a call whose `dryRun` argument is true, such as a preview with the
MCP filesystem server's `edit_file`. Compaction's modified files and the
[`team-report`](#team-report) files count the same calls. Earlier versions
counted only `Write`, `Edit`, `MultiEdit`, `create`, `str_replace`,
`str_replace_based_edit_tool` and `notebook_edit` (which no longer counts), so
they warned about sessions that wrote files with `apply_patch`, `write_file`,
`NotebookEdit`, `str_replace_editor`, Amp's `edit_file` and `create_file`, or
an MCP tool.

`lint` refuses a session in which an event the enabled rules read has data
that is not a JSON object, with the same `Error: session event data must be
an object: ...` message on stderr and exit code 1 as `cost`, `stats` and the
other commands in
[Sessions with non-object event data](#sessions-with-non-object-event-data).
It checks every event while `post-compaction-regression` is enabled, since
that rule reads every event. With `--all`, `lint` still reports every other
session, prints one `Error: session <id> event data must be an object: ...`
line on stderr per refused session, and exits 1. Earlier versions printed
`[lint] Rule '...' failed: ...` to stderr for such a session, then
`✓  No issues found` and exit code 0.

If a rule raises, the other rules still run, but the report is incomplete and
never shows `✓  No issues found`. The text report lists each rule that could
not run:

```
Could not run 1 rule(s) in session 3f9a2c1b7d4e, so these findings are incomplete:
FAILED no-output               RuntimeError: boom

0 error(s), 0 warning(s), 0 info(s). 1 rule(s) could not run. Exit code: 1
```

`--format json` prints one object per session (a list when `--all` finds
more than one session) with
`session_id`, `errors`, `warnings`, `infos`, `findings` (each with `rule`,
`level`, `message`, `line_start` and `line_end`) and `rule_errors` (each with
`rule`, `error_type` and `message`; empty when every rule ran). Refused
sessions are left out of the JSON list and reported on stderr.

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Every rule ran on every session, with no ERROR finding (and, with `--strict`, no WARN) |
| `1` | An ERROR finding, a WARN with `--strict`, a rule that could not run (with or without `--strict`), a refused session, or no matching session |

#### Masked test exit codes

In `python3 -m pytest -q 2>&1 | tail -5` the shell reports the exit code of
`tail`, not pytest's. When a run outlasts Claude Code's Bash timeout, Claude
Code moves it to the background and later sends a `<task-notification>` whose
summary gives only that exit code: `Background command "python3 -m pytest -q
2>&1 | tail -5" completed (exit code 0)`. An agent that reports a pass from it
without reading the output can report a failing suite as passed. Two rules,
both `WARN`, look for this:

- `masked-exit-code` flags a shell tool call that runs a test runner in a
  pipeline element other than the last, such as `pytest | tail`,
  `npm test |& head` or `(cd web && npm test) | tail`, unless the command
  turns on `pipefail` (`set -o pipefail`, `set -euo pipefail`,
  `bash -o pipefail`, zsh `setopt pipefail`) or reads `$PIPESTATUS` (zsh and
  fish `$pipestatus` count too). Either counts anywhere in the command, also
  after the pipeline or inside a subshell. `set +o pipefail`, `-o pipefail`
  given to another command, a comment and a word that only contains
  `pipefail` do not count. When the call's result names a `backgroundTaskId`
  at its top level, or starts with `Command running in background with ID:`,
  as a Claude Code import records it, the message says the run went to the
  background, so the agent is told only that exit code. The finding is at the
  tool call.
- `unread-pass-claim` flags the reply that ends the agent's turn after a user
  prompt whose `<task-notification>` reported exit code 0 for such a command,
  when the reply claims a pass and nothing in the turn read the result. The
  turn runs to the next user prompt that is not a task notification, or to the
  next task notification after the agent ended its turn, since in a `claude
  -p` session every later prompt is a notification. The agent ended its turn
  when it replied with text and made no tool call after it; a reply whose
  recorded `stop_reason` is `tool_use` did not end it, and neither did one
  while a tool call had no result, which keeps the turn open until a prompt
  that is not a notification, an end marker or the session's end. A response
  the recorder marks as the turn's end, a hook's Stop event or a `stop_reason`
  of `end_turn`, ends the turn there. A subagent's conversation recorded
  inline is not part of the turn, though a read or test run in it counts.
  Notices that arrive together, before any reply, share the reply after them,
  and that reply gets one finding. The reply is the turn's last assistant
  response with text in it. Reading the result is a tool call in the turn with
  an argument that names the notice's `<output-file>` by its path, its
  `/private` alias on macOS or its file name (a Read, a Grep, or a shell
  command such as `tail FILE`), a task-output tool (`TaskOutput`,
  `BashOutput`) for the notice's task ID, or a new test run that did not go to
  the background, whose output the agent saw. Any test run counts, also one of
  a single file or one with no recorded result. A read before the notice does
  not count: the run may not have finished. The notice is matched to the
  command by the background task ID its result named, or, when no recorded
  call named that ID, by the command the notice quotes. The message names the
  output file and says when the claim is the session's last assistant
  response, the `result` that `claude -p` prints. The finding is at the reply.

A claim is a sentence that says passed, pass or exit code 0, or says
succeeded, successfully, green or completed cleanly about tests, a suite, a
run, checks or everything ("committed the fix successfully" is not a claim),
and does not negate, ask, state an intent
(`let me`, `I'll`, `to check`, `whether`) or hedge (`should`, `will`, `if`), or
report a failure. A reply that reports failing tests (`3 failed`,
`test_parser failed`, a pytest `FAILED` line), says the output or result was
not read, or says the exit code is the pipe's (`tail's exit code`), is not a
claim. "No failures", "0 failed", "fixed the failing tests" and "previously 3
tests failed" do not count as reporting a failure. Neither rule reads the
output file, which is in a temporary directory and usually gone when the
session is linted.

A runner is the words a command starts with, after environment assignments,
reserved words (`!`, `if`, `do`, `while`) and wrappers with their options
(`uv run`, `poetry run`, `npx`, `pnpm exec`, `env`, `time`,
`timeout DURATION`, `sudo`, `nohup`, `stdbuf`, `xvfb-run` and similar).
Options before the subcommand are skipped, as in `make -C web test`,
`npm --prefix web test`, `cargo +nightly test` and `python -X dev -m pytest`.
`python` also matches `python3` and `python3.12`. A command path such as
`.venv/bin/pytest` or `./node_modules/.bin/jest` matches by its last part. A
runner inside a group piped into another command is masked too: a `( )`
subshell, a `{ }` block, or a whole `if ... fi`, `for`, `while`, `until` or
`select ... done`, or `case ... esac`, as in `for f in a b; do pytest $f;
done | tail`. Function bodies are read, and `case` patterns such as `a|b)`
are not pipes. The script of `bash -c SCRIPT` (or `-lc`, also for `sh`, `zsh`
and `fish`) is read, as is a command recorded as a list, as Codex records
`["bash", "-lc", SCRIPT]`, and so is a `$( )` or backtick substitution,
also inside double quotes, and a `coproc`. Single-quoted and escaped text,
comments and heredoc bodies are not read as code.
A run that only lists or collects tests (`--collect-only`, `--version`,
`--listTests`, `-list`) is not a test run, and neither is `command -v`. A
quoted or escaped `|`, as in `pytest '|' tail`, is still read as a pipe, and
a script given to a shell on its standard input, as in `bash <<EOF`, is not
read.

The defaults are `pytest`, `py.test`, `python -m pytest`, `python -m unittest`,
`tox`, `nox`, `npm test`, `npm t`, `npm run test`, `pnpm test`, `pnpm t`,
`pnpm run test`, `yarn test`, `yarn run test`, `bun test`, `deno test`,
`go test`, `cargo test`, `cargo nextest`, `jest`, `vitest`, `yarn jest`,
`yarn vitest`, `pnpm jest`, `pnpm vitest`, `mocha` and `make test`. Set
`runners` on a rule to replace them for that rule; the two rules read their
own setting. A runner whose first word holds a `/`, such as
`scripts/test.sh`, matches that path, with or without `./` or a directory
before it, and no other file with the same name. A `runners` value that is not
a list of non-empty strings makes the rule fail, so the report lists it as not
run:

```json
{
  "masked-exit-code": {"runners": ["pytest", "python -m pytest", "scripts/test.sh"]},
  "unread-pass-claim": {"runners": ["pytest", "python -m pytest", "scripts/test.sh"]}
}
```

Set `"enabled": false` to turn either rule off. At `WARN` they change the exit
code only under `--strict`. The `post-compaction-regression` rule and
[`compaction --behavior-diff`](#compaction) do not compare them: test runs come
late in a session, so they would look like a regression after any compaction.

### `postmortem`
```
agent-strace postmortem [session-id] [--list] [--stale-after SECONDS] [--agents-md FILE]
```
Generate a structured postmortem for failed or crashed sessions. `watch`
writes a lightweight heartbeat while monitoring; if the heartbeat becomes
stale and the session has no clean `SESSION_END`, `postmortem` classifies the
crash and writes `.agent-traces/<session-id>/postmortem.md` with recovery
context. A `SESSION_START` after the last `SESSION_END` (a resume) reopens the
session, so that `SESSION_END` and its exit code no longer count. An `ended_at`
in `meta.json` that is not a usable time reads as no end.

| Flag | Description |
|---|---|
| `--list` | List crashed sessions and write missing `postmortem.md` files |
| `--stale-after SECONDS` | Heartbeat age before a session is treated as crashed (default: 30) |
| `--agents-md FILE` | AGENTS.md file used for instruction-violation checks (default: `AGENTS.md` in the current directory) |

### `standup`
```
agent-strace standup [session-id] [--no-llm]
```
Deprecated: removed in 1.0.0; use [`agent-strace explain`](#explain). See [Deprecated commands](labs.md#deprecated-commands).

Structured standup from a session trace. No LLM required. Covers files touched, approaches tried, dependencies added, TODOs written.

Two or more failed tool calls in a row make an approach, named after the tool call whose failure came first. A failed tool call is an `error` event linked to the call, or a `tool_result` with `is_error: true`, `success: false`, a nonzero `exit_code` or a `status` of `error`, `failed`, `failure` or `timeout`. A `tool_result` with `is_error: false`, `success: true`, `exit_code: 0` or a `status` of `success`, `succeeded`, `ok` or `completed` succeeded, whatever its text says. A result with `status: "cancelled"` is neither. Status matching ignores case and surrounding spaces. Only a result that records none of these is judged by the words "error", "failed" or "traceback" in its content. The approach shows as "Tried and abandoned" when a later tool call succeeds. If the trace ends first, it shows as "Still failing when the session ended" when a `session_end` event or the session's end time comes after the failures, and as "Still failing when the trace ends" otherwise, for example while the session is still running.

---

## Labs: Context and skills

### `context-score`
```
agent-strace context-score [--file AGENTS.md] [--history N] [--compare]
                           [--min-sessions N] [--format text|json]
```
Compare efficiency stats across AGENTS.md, CLAUDE.md, or GEMINI.md versions. Sessions are grouped by context-file hashes from `config-watch`. Each dimension (cost, tool calls, lint findings, scope violations per session) scores `50 + 100 × (baseline − current) / baseline`, clipped to 0–100; the overall score is their mean. With no version history it reports current-version stats only.

Like `config-watch`, run it from the repository root. It reads the context file from the current directory. It reads the sessions and the `config-watch` snapshots from the trace store, and uses only the snapshots taken in the current directory. If the current directory cannot be read, it prints one error line and exits 1.

Read with care:
- Efficiency proxies, not outcomes. Tests, task success, merges, and reverts are not measured.
- 50 means no change vs baseline, which grades F (A ≥ 90 … F < 60).
- Lower cost or fewer tool calls scores higher, even if the agent skipped work.
- Before/after only: no task-mix control, no confidence intervals, default minimum 5 sessions per version.
- Baseline is the oldest version, or the previous version with `--compare`.
- Sessions that start before the first `config-watch` snapshot count as the current version.
- Sessions are not filtered by repository. If several repositories share a trace store, the sessions of all of them are scored.
- Cost is the `agent-strace cost` total at the default model. Sessions it refuses are reported as `N not priced` and left out of cost averages (`avg_cost` is `null` in JSON when none is priced), and the cost dimension needs `--min-sessions` priced sessions per version.
- Lint findings, redundant reads and context saturation come from `agent-strace lint`. Sessions it refuses or where a lint rule could not run are reported as `N not linted` (`unlinted_sessions` in JSON) and left out of those averages, which show `n/a` in text and `null` in JSON when no session is linted. The lint dimension needs `--min-sessions` linted sessions per version.
- Ignores skills and whether the agent read the context file. For adoption, see [skills.md](skills.md). For controlled instruction evidence, see [instruction-compliance.md](instruction-compliance.md).

| Flag | Description |
|---|---|
| `--file PATH` | Context file to score, relative to the current directory; defaults to the first existing AGENTS.md, CLAUDE.md, or GEMINI.md |
| `--history N` | Days of session history to analyse; default is `30` |
| `--compare` | Compare current context version against the previous version |
| `--min-sessions N` | Minimum sessions per version before scoring; default is `5` |
| `--format text\|json` | Output format (default: `text`) |

### `skills`
```
agent-strace skills [SESSION_ID] [--since DATE] [--workspace PATH]
                    [--skills-dir DIR ...] [--min-sessions N]
                    [--from-claude [--claude-dir DIR] | --from-copilot [--copilot-dir DIR]
                     | --from-codex [--codex-dir DIR]] [--format text|json]
```
Skill adoption from recorded behavior: available → loaded → followed → outcome. Counts and signals only, no score. Omit `SESSION_ID` to aggregate per skill. Skills with `disable-model-invocation: true` are listed as user-only instead of never loaded, and alias or forwarder skills get hints. To test whether a skill loads when it should, use [`skills eval`](#skills-eval). See [skills.md](skills.md).

| Flag | Description |
|---|---|
| `SESSION_ID` | Session ID or prefix. Omit for aggregate mode |
| `--since DATE` | Aggregate window. Accepts ISO dates or durations like `30d`; default is `30d` |
| `--workspace PATH` | Repository root for skill discovery when a session has no `session_start` cwd; default is the current directory |
| `--skills-dir DIR` | Extra skill directory to scan (plugin or app-bundled skills). Repeatable |
| `--min-sessions N` | Minimum sessions for the never-loaded and user-only lists and for each group in the loaded vs not-loaded comparison; default is `5` |
| `--from-claude` | Read existing Claude Code transcripts (`DIR/projects/*/*.jsonl`) instead of the trace store. Writes no persistent trace store; uses a temporary directory deleted on exit. Imported events are redacted as in `import` |
| `--claude-dir DIR` | Claude Code config directory for `--from-claude`; default is `$CLAUDE_CONFIG_DIR`, else `~/.claude` |
| `--from-copilot` | Read existing GitHub Copilot CLI and app session logs (`DIR/session-state/*/events.jsonl`) instead of the trace store. Same temporary store as `--from-claude`. Availability is the skill list each session recorded |
| `--copilot-dir DIR` | Copilot home for `--from-copilot`; default is `$COPILOT_HOME`, else `~/.copilot` |
| `--from-codex` | Read existing Codex rollouts (`DIR/sessions/**/rollout-*.jsonl` and `DIR/archived_sessions/**/rollout-*.jsonl`) instead of the trace store. Same temporary store as `--from-claude`. Availability is the skill list each session recorded |
| `--codex-dir DIR` | Codex home for `--from-codex`; default is `$CODEX_HOME`, else `~/.codex` |
| `--format text\|json` | Output format |

With no sessions in the trace store, the command prints how to read Claude Code, GitHub Copilot or Codex history or set up capture instead of an empty report. In JSON mode the report is still printed and the hint goes to stderr.

When sessions are left out of the aggregate, the first line says how many and why, for example `Skills across 2 of 7 sessions since 2026-10-16 (5 started before the window)`. Reasons: the session started before the `--since` window, or its stored trace cannot be read or its start time is not usable (shown as `unreadable or malformed`). With the `--from-*` flags, sessions that `skills eval` ran in its temporary workspaces are left out too, and stderr gives the count. JSON adds `sessions_total` and `sessions_excluded`. With `--from-claude`, transcripts that share a session ID are merged into one session, and the `Read N Claude Code session(s)` line says how many. With `--from-claude`, only regular `.jsonl` files are read, each as [`import`](#import) reads it. A transcript is counted as unreadable when it cannot be read, has no Claude Code transcript record, or has no usable session ID. The three `--from-*` flags are mutually exclusive. With `--from-copilot` or `--from-codex`, the `Read` line also says how many sessions recorded their skill list and what was skipped, and JSON `availability_basis` is `recorded` or `mixed`. With `--from-copilot`, skill directories that recorded loads point to are scanned like `--skills-dir`, and a builtin skill path from a deleted Copilot CLI version resolves to the newest installed version. With `--from-copilot` or `--from-codex`, a record timestamp that cannot be read as a time from 1970 on, such as a negative number or an integer too large for a float, is ignored, and the event takes the time of the event before it or of the session start. The log formats are internal to each agent and can change; see [skills.md](skills.md#quick-start).

### `skills eval`
```
agent-strace skills eval CASES_FILE (--agent claude|copilot | --agent-cmd TEMPLATE | --from-traces DIR)
                         [--runs N] [--timeout SECONDS] [--case ID ...]
                         [--workspace PATH] [--skills-dir DIR ...]
                         [--save-traces DIR] [--keep-workspaces] [--format text|json|markdown]
                         [--fail-on-miss] [--fail-on-false-trigger]
```
Experimental skill trigger eval. Runs each case's prompt through a headless agent N times in a temp workspace, captures each run with agent-strace hooks, and counts the runs in which the model loaded the skill. Optional instruction and expected-action fields add compliance evidence without adding a score. Cases whose skill sets `disable-model-invocation: true` are marked user-only. See [skills-eval.md](skills-eval.md) and [instruction-compliance.md](instruction-compliance.md).

The one-word spelling `skills-eval` is deprecated and will be removed in 1.0.0; use `agent-strace skills eval`. See [Deprecated commands](labs.md#deprecated-commands).

| Flag | Description |
|---|---|
| `CASES_FILE` | JSON list of `{id, skill, prompt, should_trigger}` with optional `fixture_dir`, `runs`, `note`, `instructions`, and `expected_actions` |
| `--agent claude\|copilot` | Run a preset headless command. Presets never approve every tool |
| `--agent-cmd TEMPLATE` | Custom agent command. Placeholders: `{prompt}` (required), `{workspace}`, `{trace_dir}`, `{hooks_plugin_dir}`, `{claude_settings}` |
| `--from-traces DIR` | Score recorded runs in `DIR/<case_id>/<run>/` instead of running an agent |
| `--runs N` | Runs per case without its own `runs`; default is `3` |
| `--timeout SECONDS` | Per-run timeout; default is `300` |
| `--case ID` | Only this case. Repeatable |
| `--workspace PATH` | With `--from-traces`: repository root for skill discovery when a run has no recorded cwd, and where the case's `SKILL.md` is read for its invocation settings when the case has no `fixture_dir` |
| `--skills-dir DIR` | Extra skill directory to scan. Repeatable |
| `--save-traces DIR` | Copy each run's trace store to `DIR/<case_id>/run-<n>/` with `run.json`. Must be new or empty |
| `--keep-workspaces` | Keep each run's temp workspace, traces, and agent logs |
| `--format text\|json\|markdown` | Output format (default: `text`) |
| `--fail-on-miss` | Exit 1 if a should-trigger run missed or was unscored |
| `--fail-on-false-trigger` | Exit 1 if a should-not-trigger run loaded the skill or was unscored |

### `compaction`
```
agent-strace compaction [SESSION_ID] [--diff] [--behavior-diff]
                         [--compaction-threshold RATIO]
```
Detect provider-reported input-token drops between consecutive model requests
and report the context discarded by compaction.

| Flag | Description |
|---|---|
| `SESSION_ID` | Session ID or prefix (default: latest) |
| `--diff` | Classify constraints, decisions, and file context as survived or likely dropped |
| `--behavior-diff` | Compare lint findings, re-reads, loops, and exploration around compaction |
| `--compaction-threshold RATIO` | Minimum token drop ratio (default: `0.50`) |

The discarded context is priced at the model's input rate. The rate is found
as [`cost --breakdown provider`](#cost) finds it, Bedrock premium included. A
model with no price uses $3 per 1M tokens.

`--behavior-diff` counts context saturation with the `context-saturation` rule
of [`lint`](#lint) at its default threshold, so the two agree. Earlier versions
replaced the rule's count with their own check whenever an event recorded input
tokens, and `compaction` exited 1 with an `OverflowError` for a count such as
`10**400`.

See the [context compaction guide](compaction.md) for interpretation and live
checkpoint setup.

### `token-budget`
```
agent-strace token-budget [session-id] [--warning-threshold FRACTION]
```
Show how full the model's context window is at each LLM request. The model is detected from the session (default: latest). A request's input tokens are the whole prompt it sent, so each request's fill is its own input tokens divided by the context limit; requests are not added together. A request at or above `--warning-threshold` of the limit (default: `0.9`) is marked `← warning`.

The context limit comes from a bundled table. Each entry is the most input tokens one request to the model can carry. Each Claude model's entry is its window from Anthropic's [models overview](https://platform.claude.com/docs/en/about-claude/models/overview): 1,000,000 tokens for Opus 4.6 and later Opus models, Sonnet 4.6 and later Sonnet models, Haiku 5.5, and every Fable and Mythos model, and 200,000 for Opus 4.5 and earlier, Sonnet 4.5 and earlier, Haiku 4.5 and the Claude 3 models. Each OpenAI, Gemini and Amazon Nova entry is from the model's page: the maximum input that the page states, when that is no larger than the context window, and the context window otherwise. So `gpt-5` gets 272,000, the maximum input on its page, not its 400,000 context window. The model name finds its entry by the **Model names** rule of [`cost`](#cost). So `us.anthropic.claude-sonnet-4-5-20250929-v1:0`, `anthropic/claude-sonnet-4-5` and `claude-sonnet-4.5` get the 200,000 limit of `claude-sonnet-4-5`, and `o1-mini-2024-09-12` gets the 128,000 limit of `o1-mini`. A model with no entry, such as `mistral-large-latest`, has no known limit. Then the header says `Context limit: unknown tokens`, each fill and the `Current` and `Peak` lines show `n/a`, no request is marked, and no `Headroom` line is printed. For such a model, [`watch`](#watch) gives no `--max-context-pct` alert, and [`compaction`](#compaction), `--checkpoint-at` and the `context-saturation` rule of [`lint`](#lint) use a limit of 200,000 tokens.

The input tokens are read the way [`compaction`](#compaction) reads them: provider keys such as `input_tokens` or `prompt_tokens`, nested `usage` objects, and Anthropic cache read and write tokens. A request with no count is estimated from the size of its own recorded data and shown with `~`. That data may not hold the whole prompt, so an estimated fill can be lower than the real one.

Below the table: the last request's fill (`Current`), the highest fill and the request it came from (`Peak`, which can be higher than `Current` after compaction), the tokens left at the last request (`Headroom`), and the input tokens sent over all requests added together (`Input sent`, a volume figure, not a fill).

### `freshness`
```
agent-strace freshness [--since YYYY-MM-DD] [--scope GLOB] [--repo PATH]
```
Check how stale the agent's last view of the codebase is. Reports the files changed since the last session and a freshness score from 0 to 100. A score of 100 means nothing changed.

The base is the newest commit on the first-parent chain of HEAD made at or before the start of the newest session. A commit from a branch merged after that time does not count as seen. When no commit is that old, the base is the empty tree, so every file in HEAD shows as added. Each changed file has git's change type: added, deleted, modified or renamed. A renamed file shows under its new name.

| Flag | Description |
|---|---|
| `--since YYYY-MM-DD` | Use 00:00 UTC on this date instead of the start of the newest session |
| `--scope GLOB` | Count only the files that match `GLOB` as in scope |
| `--repo PATH` | Check the repository that contains `PATH`. Default is `.` |

File names and globs are relative to the repository's top level, as git prints them. So `--scope 'src/**'` matches `src/app.py` from any directory of the repository.

Without `--scope`, the scope list comes from `CLAUDE.md` at the repository's top level. If that file lists no globs, it comes from `AGENTS.md` there. The list is the `-` and `*` bullets under a heading line that ends in `:` and mentions scope, files, include or watch. The bullet marker and any backticks around the glob are removed. With no scope list, every file is in scope.

`freshness` prints one line to stderr and exits 1, with no report, when:

- The store has no session and `--since` is not given. The line starts with `No sessions found.`
- The newest session has no usable start time and `--since` is not given.
- `--since` is not a date in the form `YYYY-MM-DD`.
- The path does not exist, is not in a git repository, or the repository has no commits.
- git is not installed, fails, or runs longer than 30 seconds.
- The repository is a shallow clone with no commit that old. Run `git fetch --unshallow`, or pass a later `--since`.

### `config-watch`
```
agent-strace config-watch snapshot [--label TEXT] [--watch PATH]
agent-strace config-watch check [--format text|json] [--watch PATH]
agent-strace config-watch history [--format text|json]
agent-strace config-watch affected [--since DURATION] [--format text|json]
```
Track changes to AGENTS.md and other config files. `check` exits 1 when config has changed (CI gate).

In `affected`, `--since` takes a duration as `Nd`, `Nh`, `Nm` or `Ns`, such as `7d` or `24h`, or an ISO date or time. A date, or a time with no zone, is UTC. An empty value is ignored, and any other value prints one `Error:` line on stderr and exits 1.

Run it from the repository root. It hashes the watched files in the current directory and reads `.agent-strace-watch.json` there. Snapshots are kept in `.config-snapshots.json` in the global trace store (`--trace-dir`, else `$AGENT_TRACE_DIR`, else `.agent-traces`). Each snapshot records the directory it hashed, shown as `workspace` in `history --format json`. `check`, `history` and `affected` use only the snapshots of the current directory, so several repositories can share one trace store. `affected` still lists sessions from all of them.

When the current directory has no snapshot, `check` prints `No snapshots yet for <dir>` and exits 1. If the current directory cannot be read, for example because it was deleted, `config-watch` prints one error line and exits 1.

Snapshots taken by older versions have no `workspace`. They belong to the directory that holds the trace store, which is the repository root in the default layout. With a trace store elsewhere, older versions kept the snapshots in `<parent>/.agent-traces/.config-snapshots.json`, where `<parent>` is the directory that holds the trace store. `config-watch` and `context-score` still read the untagged snapshots there, before the trace store's own, but never write to that file. A snapshot stays with the directory it hashed, so take a new one after you move or rename a repository.

### `optimize`
```
agent-strace optimize [SESSION_ID] [--target FILE] [--dataset NAME] [--dry-run] [--apply]
                      [--base-url URL] [--model MODEL] [--api-key KEY]
```
Cluster failures by root cause and propose additions to `AGENTS.md` or any instruction file. Three built-in heuristic patterns require no LLM. `--apply` keeps `\r\n` line endings in a file that already uses them and writes `\n` otherwise, on every OS.

`optimize` calls an OpenAI-compatible LLM only when it has both a URL and a key. Otherwise it uses only the heuristics. For each value, the first one that is set wins, and an empty value counts as unset:

- URL: `--base-url`, then `OPENAI_BASE_URL`, then `AGENT_STRACE_LLM_URL`.
- Key: `--api-key`, then `OPENAI_API_KEY`, then `AGENT_STRACE_LLM_KEY`.
- Model: `--model`, then `AGENT_STRACE_LLM_MODEL`, then `gpt-4o-mini`.

The POST does not follow redirects, so pass the final URL. A failed request, or a reply that is not the JSON the prompt asks for, falls back to the heuristics.

Without `--apply`, or with `--dry-run`, `optimize` prints the proposal and writes nothing. `--dry-run --apply` prints the same as `--dry-run`.

`--apply` prints no preview, so it refuses an addition with a character that the preview shows as an escape, such as ESC, a lone CR, U+202E, U+2028 or a no-break space. A tab is allowed. It prints one error line that names the cluster, exits 1 and writes nothing. Run without `--apply` to see the escapes.

`optimize` reads and writes the target as UTF-8, whatever the locale. If the target is not valid UTF-8, or cannot be read or written (for example, it is a directory), `optimize` prints one error line and exits 1. A target that is not valid UTF-8 is left unchanged, with or without `--apply`.

### `a2a-tree`
```
agent-strace a2a-tree [session-id] [--format text|json]
```
Visualise the A2A agent call graph. Exports as OTLP spans for Jaeger, Tempo, or any OpenTelemetry backend. A failed call span has status ERROR; a successful one leaves status UNSET (see [Span status](production.md#span-status)). Each agent span starts at the session's `started_at` and lasts its `total_duration_ms`. A sub-session that is not in the store starts and ends where the first call that names it starts.

Each sub-session is shown once under the agent that called it. When an agent calls the same sub-session more than once, every call is listed and the sub-session line ends with `N delegations`. A sub-session that another agent in the tree also calls (a diamond) is shown in full under its first caller and as `name  [shown above]` under the others. Only a session that is already on the path from the root is shown as `[cycle] → name`. References are not counted again in `Total agents`, the total cost, or `Max depth`. In the JSON output each session has one span with an `agent.delegations` attribute; a shared or cyclic reference adds a span link to the calling agent's span, with `agent.link` set to `shared` or `cycle`.

A sub-session that is not in the store shows as `[not found]`. When the store
refuses to read the root session or a sub-session, `a2a-tree` prints one
`Error:` line and exits 1 before it prints anything. A sub-session whose
directory, `meta.json` or `events.ndjson` is a symlink is refused too. So is a
root session whose `events.ndjson` is a symlink. See
[Sessions with mismatched or unreadable events](#sessions-with-mismatched-or-unreadable-events).

A field of an `a2a_call` event with the wrong type reads as missing. See
[Fields with the wrong type](#fields-with-the-wrong-type). A `duration_ms` or
`cost_usd` that is not a number, or is negative, NaN, infinity, or too large
for a float, reads as 0. Only `success: false` marks a call failed. A call
with any other `success` value, or with none, counts as successful.
`--format json` refuses a call time that OTLP cannot carry, as
[Sessions with unusable event timestamps](#sessions-with-unusable-event-timestamps)
describes. It also refuses a `started_at` that is not a Unix time in seconds,
or that OTLP cannot carry, in any session of the tree.

---

## Labs: Evaluation and fixtures

### `eval`
```
agent-strace eval [gate] [session-id] [--config FILE] [--baseline FILE]
                  [--save-baseline FILE] [--tolerance N] [--format table|json]
agent-strace eval run [session-id] [--config FILE] [--format table|json]
agent-strace eval compare <session-a> <session-b> [--config FILE]
agent-strace eval ci [session-id] [--config FILE] [--baseline FILE]
                     [--save-baseline FILE] [--tolerance N] [--github-summary]
agent-strace eval dataset add --session ID [--label TEXT] [--dataset FILE]
agent-strace eval dataset list [--dataset FILE]
agent-strace eval dataset export [--dataset FILE]
agent-strace eval dataset auto [--name NAME] [--filter FILTER] [--since Nd] [--label TEXT]
```
Gate the latest or selected session against named, raw-value criteria. The direct
command exits `1` when a criterion fails or a score regresses beyond the allowed
tolerance, making it suitable for CI. The `run`, `compare`, and `ci` subcommands
remain available for legacy normalized scorers. The legacy `llm_judge` scorer
takes `base_url`, `api_key` and `model` from its entry under `scorers`, and a
missing or empty one from the same environment variables as [`optimize`](#optimize).

The direct command is the `gate` subcommand, so `agent-strace eval gate
[session-id]` and `agent-strace eval [session-id]` run the same check. It
needs a config with a non-empty `evals` list. A config that is missing or
cannot be read prints `Eval config error: <why>` on stderr and exits `1`.
`--format text` is the same as `table`. With `--save-baseline`, it exits `0`
once the file is saved, even when a criterion fails. When
`GITHUB_STEP_SUMMARY` is set, it appends a Markdown table of the results to
that file.

The legacy `files_scoped` scorer measures the fraction of file operations inside
`allowed_paths`. It counts direct file-read calls (`Read`, `View`, `read_file`,
`file_read` and `open_file`), files named by edit tools such as `Write`,
`Edit`, `MultiEdit` and `NotebookEdit`, and text editor calls
(`str_replace_editor` or `str_replace_based_edit_tool`, also after an
`mcp__<server>__` prefix). A text editor `view` of a file or a directory
counts as a read. A read can name its file in any path
argument, such as `file_path`, `path`, `filePath`, `absolute_path` or
`target_file`. Each file in an `apply_patch` call counts once. Only tool calls
count. Searches such as
`Grep`, shell commands and `FILE_WRITE` events are excluded. An empty list
or no file operations gives a score of 1.0.

Each allowed path covers itself and its descendants. Both `src` and `src/`
allow `src/a.py` but exclude `src-old/a.py` and `src/../a.py`. The scorer
resolves relative paths on both sides against the session's
`attribution.working_dir`. If that is missing or relative, it uses the `cwd`
of the `session_start` event if absolute. It collapses `.`, `..` and repeated
slashes without reading the filesystem. Without an absolute directory,
relative paths match only relative entries and absolute paths match only
absolute entries. In that case, `.` excludes paths like `~/file`, Windows
drive paths and URIs. For absolute Windows paths, only the drive letter
ignores case: `C:/Repo` matches `c:/Repo` but not `C:/repo`. Violations show
the paths as recorded.

When a scorer type appears more than once in `scorers`, `compare` numbers its
rows in configuration order, such as `regex [1]` and `regex [2]`.

The direct command, `run`, `compare` and `ci` print `Session not found: <id>`
and exit `1` when a session ID or prefix matches no session. With no ID and no
sessions, the direct command, `run` and `ci` print `No sessions found.` and
exit `1`. Earlier versions of `run` and `ci` printed `No sessions found.` for
an unknown ID.

`run` and `ci` save their results to `<trace-dir>/<session-id>/eval.json`,
replacing the file an earlier run wrote, and print
`Eval results written to <path>` on stderr. `ci --save-baseline` saves it too.
The file is a JSON object with `version` (`1`), `session_id`, `command`
(`eval run` or `eval ci`), `evaluated_at` (Unix seconds),
`agent_strace_version`, `passed`, `pass_count`, `fail_count`,
`weighted_score` and `results`: one entry per scorer, in config order, with
`scorer`, `score`, `threshold`, `passed` and `reason`. A scorer that fails is
a verdict and is saved. [`export --scores`](#export),
[`export --format otlp-genai`](#export), [`dashboard --trend`](#dashboard) and
`eval dataset auto --filter low-eval-score:N` read the file. Earlier versions
wrote no eval.json, so those readers found no scores unless one was written by
hand.

`run` and `ci` save nothing when a scorer could not judge the session: an
unknown scorer type, a `regex` scorer with an unknown event type or a bad
pattern, an `llm_judge` with no endpoint or key or whose request or reply
failed, a `custom` scorer that raised, or a `cost_under` scorer that could not
estimate the cost. They also save nothing when a score or threshold is not a
finite number, such as `threshold: nan`. They then print
`Eval results not saved: <why>` on stderr and leave an earlier eval.json as it
was. The report and the exit code do not change. An unknown session saves
nothing either.

The direct command and `compare` do not write eval.json. The direct command's
values are raw measurements, such as dollars, seconds, counts or a status, and
the readers of eval.json take each score as a number from 0 to 1. Its
`--save-baseline` file keeps its results.

`ci` prints its table on stderr and ends with a `CI: PASS` or `CI: FAIL` line
there. `--github-summary` appends a Markdown summary to the file that
`GITHUB_STEP_SUMMARY` names, or, when that is not set, writes it to
`.agent-traces/eval-summary.md` in the current directory.

`ci --baseline FILE` fails when a score is more than `--tolerance` below the
score that `ci --save-baseline` saved for that scorer. The file must be a
UTF-8 JSON object that maps scorer names to finite numbers. Repeated scorers
use numbered keys such as `duration_under [1]` and `duration_under [2]`, in
configuration order within each type. The GitHub summary uses the same labels.
Keep that order stable across runs. A single occurrence uses the plain name.
Types absent from either side are ignored for comparison. For each type present
on both sides, the labels must match exactly, including the numbers. If you add,
remove or reorder occurrences, rerun `ci --save-baseline` on the reference
session. Labels alone cannot detect a reorder with the same count. `ci`
checks every scorer against the baseline, even when another one misses its
threshold, and counts a scorer that fails both checks once. Earlier versions
saved one score per type, so a repeated type kept only its last score and
compared every occurrence with it. They also skipped the baseline check when
any scorer missed its threshold.

If the labels mismatch, the file is missing or unreadable, the JSON is not an
object, or a score is not a finite number, `ci` prints `Baseline error: <why>`
on stderr and exits `1`. It prints the table and saves eval.json first, and
writes no `--github-summary`. A file that the direct command's
`--save-baseline` wrote holds text and an object, so `ci` refuses it. Earlier
versions compared none of its scores and passed. They also passed when the
file was missing or could not be read, or held a score of NaN, -Infinity,
false or null. Some other files stopped `ci` with a traceback.
`--save-baseline` saves and exits `0` without reading `--baseline`.

The direct command's `--baseline` prints `Baseline error: <why>` and exits `1`
for JSON nested too deeply. Earlier versions stopped with a traceback.

The direct command's `--baseline` also refuses a score of NaN, Infinity
or -Infinity, or a number such as `1e400` that reads as infinity, under any
name. For a criterion whose `fail_on` is `above`, `at_or_above`, `below` or
`at_or_below`, it refuses a baseline score that is not a finite number:
`true`, `false`, text such as `"abc"` or `"NaN"`, or an int too large for a
float. Text that is a number, such as `"100"`, reads as that number. An
`equal` or `not_equal` criterion compares any other score as it is. Each
refusal prints `Baseline error: <why>` and exits `1` before the table, so it
saves no `--save-baseline` file and writes no step summary. Earlier versions
showed such a criterion with no score and failed it. An `equal` or `not_equal`
criterion with a NaN or infinite baseline failed on every run, and
`--format json` wrote a bare `NaN` or `Infinity`, which is not JSON.

`eval dataset add` appends one entry for `--session ID` with an optional
`--label TEXT`. It prints `Added session ID to dataset FILE` to stderr.

`eval dataset list` prints one row per entry to stdout, with the `entry_id`,
`session_id`, and label if present.

`eval dataset export` writes one JSON object per line to stdout. Each object
contains `entry_id`, `session_id`, `label`, `added_at` (Unix seconds), and
`scorers`.

For all three commands, `--dataset FILE` selects the dataset file. The default
is `.agent-traces/datasets/default.jsonl` relative to the current directory.
To read or update a dataset created by `auto` in a different location, pass its
path with `--dataset FILE`.

`eval dataset auto` adds sessions from the last `--since` days (default: `7d`)
that match `--filter` (default: `has-errors`) to
`<trace-dir>/datasets/NAME.jsonl`, or to
`<trace-dir>/workspaces/<id>/datasets/NAME.jsonl` when `AGENT_STRACE_WORKSPACE`
is set. `--dataset FILE` writes to a different path.
`agent-strace optimize --dataset NAME` reads the same file.

In `eval dataset auto`, `--since` is `N` or `Nd`, such as `7`, `7d` or `0.5d`.
N is ASCII digits with at most one `.` between digits. `0d` selects nothing.
Any other value, an empty one too, prints
`invalid --since value: use a number of days as N or Nd, such as 7d` on stderr
and exits 1. It adds no session and writes no `--dataset` file.

The `has-errors` filter and the `error_count` scorer count `error` events and
[failed model requests](production.md#session-error-counts), each failed request once. A cancelled request is not an error.

`--filter` also accepts `high-retry`, `cost-above:N`, `wide-blast`,
`long-duration:Ns` and `low-eval-score:N`. `cost-above:N` adds sessions whose
`agent-strace cost` total, with its default model, is above $N. Earlier
versions priced each session's token count at a flat $3 per million. A session
that `agent-strace cost` refuses never matches it. `low-eval-score:N` adds
sessions whose eval.json scores, from `eval run` or `eval ci`, average below
N. A session with no eval.json never matches it.

Configure named criteria in `.agent-evals.yaml`:
```yaml
evals:
  - name: cost-ceiling
    scorer: cost_usd
    threshold: 0.50
    fail_on: above
  - name: no-errors
    scorer: error_count
    threshold: 0
    fail_on: above
  - name: task-completed
    scorer: session_status
    expected: completed
    fail_on: not_equal
```

Built-in scorers are `cost_usd`, `error_count`, `session_status`,
`redundant_read_ratio`, `tool_call_count`, `context_fill_ratio`,
`duration_seconds`, and `lint_violations`. A custom Python callable can be
referenced as `package.module:function` and receives session events plus any
criterion-specific parameters it declares. When a lint rule could not run, a
`lint_violations` criterion fails with no score, and its reason names the rule.

`session_status` reports `completed`, `killed` or `timeout` from the last
`session_end`, by the rules in
[Session root status](production.md#session-root-status) with `killed` for
`terminated`. So Copilot's `error` and `abort` reasons are `killed`, and so is
an exit code too large for a float. It differs from those rules in three ways:

- With no `session_end`, or when a later `session_start` (a resume) reopened
  the session, the session is `completed` when its metadata has a usable
  `ended_at` other than 0, else `killed`.
- It also reads a text exit code such as `"1"`.
- It reads a reason that is not text, such as a list, as text.

Earlier versions ignored an `error` or `abort` reason. Such a session was
`completed` with exit code `0` or none, and `timeout` with exit code `124`.
For an exit code too large for a float, they failed the criterion with no
score and the reason `int too large to convert to float`.
They read a resumed session by the `session_end` before the resume.

| Flag | Default | Description |
|---|---|---|
| `--config FILE` | `.agent-evals.yaml` | Named criteria configuration |
| `--baseline FILE` | — | Compare current raw scores with a saved baseline |
| `--save-baseline FILE` | — | Save current scores as versioned JSON |
| `--tolerance N` | `0` | Allowed fractional regression from the baseline. For a baseline score of 0 it is an absolute allowance. A negative value exits `1` |
| `--format table\|json` | `table` | Human-readable or machine-readable output |

### `score`
```
agent-strace score SUBMISSION.zip --rubric FILE [--format text|json]
agent-strace score DIRECTORY --rubric FILE --compare [--format text|json]
```
Validate an assignment bundle without extracting it, then apply a strict,
deterministic process-telemetry rubric. Comparison mode considers only direct
children with a lowercase `.zip` suffix, anonymizes input filenames, rejects
duplicate bundles, and gives equal scores the same rank with digest-stable tie
ordering.

| Flag | Description |
|---|---|
| `SUBMISSION.zip` | One canonical assignment bundle |
| `DIRECTORY` | Directory of direct lowercase `.zip` files; requires `--compare` |
| `--rubric FILE` | Required strict assignment rubric; symbolic links are rejected, and a symlink in a parent directory must be [root-owned](#symlinked-parent-directories) |
| `--compare` | Score and rank a bounded directory batch |
| `--format text\|json` | Human-readable table/detail or versioned JSON (default: `text`) |

Invalid archives and rubrics exit non-zero. A low rubric score is a report for
human review, not a pass/fail hiring gate. See [hiring.md](hiring.md). The
bundle, the comparison directory, and the rubric follow the same
[symlink rule](#symlinked-parent-directories) as `share --assignment`.

### `baseline`
```
agent-strace baseline update [--since Nd] [--output FILE]
agent-strace baseline check [session-id] [--baseline FILE] [--sigma N]
agent-strace baseline show [--baseline FILE]
```
Build and inspect a statistical profile of completed sessions, then compare a
session with that profile. The default profile path is
`.agent-traces/baseline.json` in the current directory, also when
`--trace-dir` or `AGENT_TRACE_DIR` names another store.

| Command or flag | Default | Description |
|---|---|---|
| `update` | — | Build a profile from completed sessions in the selected time window |
| `update --since Nd` | `30d` | Include sessions started within the last N days |
| `update --output FILE` | `.agent-traces/baseline.json` | Write the profile to a custom path |
| `check [session-id]` | latest | Check a session ID or prefix against the profile |
| `check --baseline FILE` | `.agent-traces/baseline.json` | Read a custom profile |
| `check --sigma N` | `2.0` | Flag metrics more than N standard deviations from the mean |
| `show --baseline FILE` | `.agent-traces/baseline.json` | Display profile statistics from a custom path |

`update --since` is the last N days, as `N` or `Nd`, such as `7`, `7d` or
`0.5d`. N is ASCII digits with at most one `.` between digits. `0d` selects
nothing. Any other value, an empty one too, prints
`invalid --since value: use a number of days as N or Nd, such as 7d` on stderr
and exits 1. That check runs before the store is read, so `update` writes no
profile and leaves the one at `--output` as it was.

`check` and `show` read a profile file, as `update` writes, from
`--baseline FILE` or the default path. It must be UTF-8 JSON, and may start
with a byte order mark. With no file at the path, they print
`No baseline found at FILE` on stderr and exit 1, and `check` adds the command
that builds one. When they cannot read the file, they print
`Could not read baseline file FILE: REASON` on stderr and exit 1. They cannot
read the file when:

- the path is empty
- the path cannot be opened, such as a directory or a file without read
  permission
- it is not UTF-8 or not a JSON object
- it nests more than 128 levels
- it holds NaN, an infinity, a float out of range or an int of more than
  4300 digits
- `cost_usd`, `tool_calls`, `duration_ms`, `error_rate` or `llm_requests` is
  not an object
- in one of those, `mean`, `min` or `max` is not a number that fits in a
  float, or `stddev` or `count` is not such a number of 0 or more

A missing key reads as 0. `created_at` and `session_count` may hold any value.
When `created_at` is not a usable time, `show` prints `build time unknown` in
place of the build time. The `Could not read` line shows each character of
FILE and REASON that `str.isprintable()` rejects as its escape, and `show`
does the same for `session_count`.

The profile tracks cost, tool calls, duration, error rate, and LLM requests.
The error rate counts [failed model requests](production.md#session-error-counts) as errors; rebuild profiles saved by earlier
versions with `baseline update` to include them.
Cost matches `agent-strace cost` with its default model. A session whose
events cannot be priced adds no cost sample. That includes a session that
`agent-strace cost` refuses, such as one with an
[unusable event timestamp](#sessions-with-unusable-event-timestamps).
Profiles saved by older versions
recorded every cost as 0, so rebuild yours with `baseline update` after
upgrading.
`check` exits with status 1 for an anomalous session, a missing session, or a
missing or unreadable baseline, so it can be used as a CI gate. See
[production.md](production.md#baseline-anomaly-detection) for an example.

`check` also scores a session with no usable end time, such as one that is still
running or was crashed or killed (an agent that `watch` kills usually never
records an end time). Its tool calls and LLM requests are the larger of the metadata
counter and the matching events, its duration runs from the start to its last
event, and its cost is priced from its events. These four only grow as a
session runs, so for an open session they count only when above the mean; a
value at or below the mean scores 0. Error rate is compared both ways. The
header shows `open session`, and the exit status follows the same rule as for
an ended session. Open sessions never go into a profile.

A session that cannot be measured at all is reported as `[UNSCORED]` with the
reason, and `check` exits 1. Earlier versions reported it as `[OK]` and
exited 0. `update` leaves such a session out of the profile. A session cannot
be measured when its metadata is missing or unreadable, or when its
`tool_calls`, `llm_requests` or `total_duration_ms` is not a usable number,
such as text, NaN or `2.5` in a count. A duration that is `null`, `false` or
empty counts as 0 ms, as a missing one does.

### `freeze`
```
agent-strace freeze [session-id] [--output FILE] [--task TEXT] [--format text|json]
```
Freeze a session's tool-call sequence as a JSON fixture containing tool names and stable input hashes, not raw tool inputs. [`regression`](#regression) compares a later session against the fixture and exits non-zero when structural divergence exceeds `--threshold` (default: `0.0`).

| Flag | Default | Description |
|---|---|---|
| `--output FILE`, `-o FILE` | `.agent-strace-fixtures/<session-id>.json` in the current directory with `--format text`; none with `--format json` | Where to write the fixture |
| `--task TEXT` | the first user prompt, else the session's command or agent name | Task description stored in the fixture |
| `--format text\|json` | `text` | `text` writes the file and prints its path. `json` prints the fixture on stdout, and writes a file only with `--output` |

### `regression`
```
agent-strace regression <fixture-file> [session-id] [--threshold N] [--format text|json]
```
Compare a session's tool-call sequence with a fixture that [`freeze`](#freeze)
wrote, for example in CI after a prompt or model change. The session defaults
to the latest. Each step is a tool name and a hash of its input. The
divergence score is the edit distance between the fixture's steps and the
session's, divided by the length of the longer list, so it runs from 0 (the
same) to 1. The report lists the steps that moved. A fixture step that the
session lacks is paired with a new session step of the same tool, as
`changed input`, or else is `removed`. A new session step is `added` only when
every fixture step of its tool is in the session too, so the list can miss an
added step that the score counts, as in the example below.

`regression` exits 1 when the score is above `--threshold`, and 0 otherwise.
It prints one line on stderr and exits 1 when it cannot read the fixture or
find the session. When no session matches the given ID or prefix, the line is
`Session not found: ID`, as `freeze` prints.

| Flag | Default | Description |
|---|---|---|
| `<fixture-file>` | required | Fixture JSON written by `freeze` |
| `[session-id]` | latest | Session ID or prefix to compare |
| `--threshold N` | `0.0` | Highest divergence score that still passes |
| `--format text\|json` | `text` | `json` prints `fixture`, `actual`, `expected_steps`, `actual_steps`, `edit_distance`, `divergence_score`, `threshold`, `exceeded` and `changes`. Each change has a `kind` of `reordered`, `changed_input`, `removed` or `added` |

```
$ agent-strace freeze <session-a>
Frozen fixture written to .agent-strace-fixtures/<session-a>.json
$ agent-strace regression .agent-strace-fixtures/<session-a>.json <session-b>
Tool-call regression report
Status:    FAIL
Fixture:   <session-a>
Actual:    <session-b>
Steps:     3 expected, 3 actual
Divergence: 1.000 (threshold 0.000)
Changes:
  removed: Read expected #1
  changed input: Bash expected #2, actual #1
  changed input: Edit expected #3, actual #2
```

### `sample`
```
agent-strace sample [--strategy worst|diverse|recent|random] [--n N]
                    [--deduplicate] [--seed N] [--output FILE]
```
Export sessions as JSONL for eval datasets. Compatible with LangSmith, Braintrust, and custom eval frameworks.

| Flag | Default | Description |
|---|---|---|
| `--strategy worst\|diverse\|recent\|random` | `worst` | How to pick the sessions |
| `--n N` | `20` | Number of sessions to sample |
| `--deduplicate` | off | Skip sessions with the same tool call sequence |
| `--seed N` | none | Random seed, for a repeatable `--strategy random` |
| `--output FILE`, `-o FILE` | `sample.jsonl` | JSONL file to write, in the current directory by default |

Each record's `score.cost_estimate` is the session's `agent-strace cost` total
with its default model, and the `worst` and `diverse` strategies rank and
compare sessions by it. Earlier versions split `llm_response` token counts
80/20 and priced them at $3 and $15 per million. For a session that
`agent-strace cost` refuses, `cost_estimate` is `null` and the session is
ranked and compared on its other scores only.

`score.error_rate`, which the `worst` and `diverse` strategies use, counts
[failed model requests](production.md#session-error-counts) as errors.

A `started_at` that is not a usable time is written as `null`, and
`--strategy recent` treats the session as the oldest. See [`list`](#list).

Sessions whose event streams cannot be read are skipped with a reported count;
the scoring count includes only readable sessions that remain after optional
deduplication. The selected records use that same in-memory snapshot, and the
output file is replaced atomically only after every record serializes. A
serialization or write failure exits nonzero without leaving partial output.

### `drift`
```
agent-strace drift (--since Nd | --current YYYY-MM-DD:YYYY-MM-DD)
                   [--baseline FILE] [--baseline-range YYYY-MM-DD:YYYY-MM-DD]
                   [--save-baseline FILE] [--threshold N] [--format table|json]
```
Detect behavioral drift across sessions. Pass `--since` or `--current`;
without either, `drift` exits 1. With `--since Nd`, the newer half of the
sessions in that window is the current set, and the older half is the baseline
unless `--baseline FILE` or `--baseline-range` supplies one. `--current`
always needs `--baseline FILE` or `--baseline-range`. Exits 1 when the drift
score is at or above `--threshold` (default: 0.20). `--save-baseline FILE` writes the
current set's fingerprint to FILE and exits 0 without comparing.

The `cost_usd` dimension uses each session's `agent-strace cost` total at the
default model. Sessions that command refuses are left out of the cost
statistics, and a `Sessions not priced` line counts them
(`baseline_unpriced_sessions` and `current_unpriced_sessions` in JSON). When one
side has no priced session, `cost_usd` scores `n/a` (`null` in JSON) and the
overall score averages the other dimensions.

The error rate counts [failed model requests](production.md#session-error-counts) as errors. Baselines saved by earlier versions
left them out; save them again to compare like with like.

`--since`, `--current` and `--baseline-range` leave out a session whose
`started_at` is not a usable time. See [`list`](#list).

`--since` is the last N days, as `N` or `Nd`, such as `7`, `7d` or `0.5d`. N is
ASCII digits with at most one `.` between digits. `0d` selects nothing. Any
other value, an empty one too, prints
`invalid --since value: use a number of days as N or Nd, such as 7d` on stderr
and exits 1. That check comes before `--baseline` is read, and
`--save-baseline` writes no file. With `--current`, `drift` does not read
`--since`.

`--baseline FILE` reads a fingerprint file, as `fingerprint --output` or
`drift --save-baseline` writes. It must be UTF-8 JSON, and may start with a
byte order mark. When `drift` cannot read it, `drift` prints
`Could not read fingerprint file FILE: REASON` on stderr and exits 1, and
`--save-baseline` writes no file. `drift` cannot read the file when:

- the path is empty
- the file is missing or cannot be read
- it is not UTF-8 or not a JSON object
- it nests more than 128 levels
- it holds NaN, an infinity, a float out of range or an int of more than 4300 digits
- its `period`, `tool_mix` or a statistic has the wrong type

A `tool_mix` value must be a number of 0 or more. A statistic's `mean`, `p50`
and `p95` must be numbers that fit in a float.

### `fingerprint`
```
agent-strace fingerprint [--sessions N] [--output FILE] [--format text|json]
agent-strace fingerprint --compare A.json B.json [--threshold N] [--format text|json]
```
Characterize an agent's recent behavior: tool mix, error rate, retry rate, file touch radius, duration, and decision depth. Saved JSON fingerprints can be used as drift baselines or compared directly.

| Flag | Default | Description |
|---|---|---|
| `--sessions N` | `20` | Number of newest sessions to characterize |
| `--output FILE`, `-o FILE` | none | Also write the fingerprint JSON to FILE. With `--format text`, only the path is printed |
| `--id ID` | `fp_` and the date of the earliest usable start | Fingerprint ID, saved as `fingerprint_id` and shown as `ID:` |
| `--compare A.json B.json` | none | Compare two saved fingerprints instead of reading the store |
| `--threshold N` | `0.20` | With `--compare`, exit 1 when the score is at or above N |
| `--format text\|json` | `text` | Output format |

`fingerprint` exits 1 when it finds no session.

Cost statistics are the `agent-strace cost` totals of the priced sessions.
`unpriced_sessions` counts the sessions that command refuses, and `cost_usd` is
`null` when no session is priced. Fingerprints saved by older versions counted
those sessions as $0.

The period runs from the earliest to the latest usable `started_at`. A session
whose start is not usable still counts. When no start is usable and `--id`
is not given, the text shows
`ID: (none)` and `Period: - to -`, and the JSON `fingerprint_id` and both
`period` fields are empty. See [`list`](#list).

`--compare` reads both files the same way as [`drift --baseline`](#drift),
and names the first file it cannot read.

---

<a id="control-and-protection"></a>

## Labs: Guardrails and security

### `watch`
```
agent-strace watch [session-id] [--agent-pid PID] [--timeout DURATION] [--budget DOLLARS]
                   [--on-violation ACTION] [--webhook URL] [--config FILE]
                   [--on-death CMD] [--policy FILE] [--rules FILE_OR_BUILTINS] [--stream-to URL]
                   [--stream-otlp] [--protocol http/json|http/protobuf] [--agent-id ID]
                   [--stream-batch-size N] [--stream-flush-interval S] [--loop-threshold N]
                   [--loop-window N] [--max-context-pct N]
                   [--compaction-checkpoint] [--checkpoint-at RATIO] [--dry-run]
                   [--tenant-id ID] [--max-retries N] [--max-cost DOLLARS]
                   [--max-duration SECONDS]
```
Live session monitor with kill-switch rules.

| Flag | Description |
|---|---|
| `--agent-pid PID` | Agent process that pause, kill and approval actions signal. A kill also signals the processes the agent started (see below). Watch exits with an error if the PID does not exist or cannot be signalled. Watch records the process start time and checks it before each signal, so it never signals a process that reused the PID (see below). Not supported on Windows |
| `--timeout DURATION` | Kill the agent once this much time has passed since watch started, whatever `--on-violation` says. Checked on every poll cycle, so an agent that writes no events is still killed. Needs `--agent-pid`; without it watch alerts and warns once. DURATION is a number of seconds, such as `90`, or one or more groups of a number and a unit, with optional spaces, such as `30m`, `2h`, `1h30m`, `1h 30m` or `5 minutes`. The units, case-insensitive, are `s`, `sec`, `secs`, `second`, `seconds`, `m`, `min`, `mins`, `minute`, `minutes`, `h`, `hr`, `hrs`, `hour`, `hours`, `d`, `day` and `days`. Watch refuses at startup, with one line and exit 1, an empty value, any other text, such as `1w`, `1h30`, `1e3m` or `-5m`, and a value that is not a finite number of seconds more than 0, such as `0`, `-5`, `nan` or `inf` |
| `--budget DOLLARS` | Kill the agent when spend exceeds this many dollars, whatever `--on-violation` says. Needs `--agent-pid`; without it watch alerts and warns once. Pass a plain number such as `5`, not `$5`; `0` kills at any spend. A negative, infinite or NaN value is refused at startup with one line and exit 1 |
| `--max-retries N` | Alert when the same `Bash` tool command runs more than N times (default: `5`). Other shell tools are not counted |
| `--max-cost DOLLARS` | Cost limit in dollars (default: `10`). Crossing it acts with `--on-violation`, so it kills only when that action is `kill`. `--budget` replaces it. A negative, infinite or NaN value is refused at startup with one line and exit 1 |
| `--max-duration SECONDS` | Time limit in whole seconds from when watch starts (default: `1800`). Crossing it acts with `--on-violation`, so it kills only when that action is `kill`. `--timeout` replaces it and takes units such as `30m`. A value of 0 or less is refused at startup with one line and exit 1 |
| `--loop-threshold N` | Alert when the same tool call and arguments repeat N times; default is 3 |
| `--loop-window N` | Number of recent events to scan for repeated identical tool calls; default is 10 |
| `--on-violation terminal\|file\|kill` | Action when a rule fires (default: `terminal`) |
| `--webhook URL` | POST each alert as JSON to this `http://` or `https://` URL. Watch refuses at startup, with one line and exit 1, a URL with any other scheme or none, no host, a bad port, spaces or control characters, or a user name or password; when `--webhook` is not given, the same check applies to `webhook.url` in the `--config` file. Redirects are not followed, so pass the final URL. Any answer other than 2xx is a failure. A URL that holds a token can go in `webhook.url` of the `--config` file instead, so it does not show in the process list |
| `--config FILE` | JSON file that sets watch limits and actions; see **Config file** below. Watch refuses a file it cannot use, with one line and exit 1, before it reads the session or writes anything. Flags given on the command line override the file |
| `--max-context-pct N` | Alert when one LLM request's input tokens, its whole context, reach N percent of the model's context limit (default: `90`). Read as for [`token-budget`](#token-budget), and a model with no known limit gives no alert. The alert fires once per crossing: a later request below N percent, such as one after compaction, re-arms it. N must be from 1 to 100; any other value is refused at startup |
| `--on-death CMD` | Shell command that watch runs once, after it sends the agent `SIGTERM`, and only if it sent it: not on `--dry-run`, without `--agent-pid`, or when the signal could not be sent (see below). `{post_mortem_path}` is replaced with the path of the post-mortem JSON file, or with nothing if watch could not write it |
| `--compaction-checkpoint` | Write a recovery checkpoint before context saturation |
| `--checkpoint-at RATIO` | Context fill ratio that triggers a checkpoint (default: `0.80`). The limit is the one a request records in `context_window`, `context_window_tokens` or `max_context_tokens`, or else is found as for [`token-budget`](#token-budget). A model with no known limit uses 200,000 tokens |
| `--policy FILE` | Scope policy file to enforce (default: `.agent-scope.json`). Watch reads its `files.write.deny` globs and alerts `ScopeWatcher: write to PATH denied by policy` once for each denied path that an edit names, from any edit tool, `file_write` event, or `apply_patch` or OpenCode `patch` call, in every shape the patch is stored. A patch is checked for each file it names, both ends of a move too. PATH is resolved as described in **Paths and edits** below. Watch reads the policy once, at startup, so a run enforces the rules it started with. Restart watch to apply an edit. A given file that is missing, can't be read, is not a JSON object, or is a pipe or another file that is not a regular file exits 2. One whose rules have the wrong shape exits 1. Both happen before watch starts; `--policy ''` keeps the default file, which may be missing. A default `.agent-scope.json` that can't be used means no scope check, and watch says so once at startup |
| `--rules FILE_OR_BUILTINS` | A JSON or YAML rules file (see **Rules file format** below), or comma-separated built-in rules such as `mcp-poisoning,loop:3/10,budget:5,timeout:30m,cognitive-debt:0.8` (see **Built-in rules** below). A value that names an existing file is a rules file. Watch refuses a value it cannot use, with one line and exit 1, before it reads the session or writes anything |
| `--stream-to URL` | POST events as NDJSON to this `http://` or `https://` URL while watching. Watch refuses at startup, with one line and exit 1, a URL with any other scheme or none, no host, a bad port, spaces or control characters, or a user name or password. Any 2xx answer is success. A failed POST prints one line that names only the URL's `scheme://host[:port]`, and watch goes on. Redirects are not followed, so pass the final URL. When watch stops, it waits up to 15 seconds for the last POST; if the wait runs out or Ctrl-C stops it, one line gives the number of events not confirmed sent |
| `--stream-otlp` | With `--stream-to`, POST OTLP/HTTP spans instead of NDJSON, as JSON unless `--protocol` says otherwise. Trailing slashes are dropped from the URL path and `/v1/traces` is appended unless the path already ends with it; the query is kept. Pass the collector base URL, such as `http://localhost:4318`. See [Live OTLP streaming](production.md#live-otlp-streaming) |
| `--protocol http/json\|http/protobuf` | With `--stream-otlp`, the OTLP/HTTP encoding: `http/json` (`application/json`) or `http/protobuf` (`application/x-protobuf`), which Phoenix needs. Without the flag, watch reads `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`, then `OTEL_EXPORTER_OTLP_PROTOCOL`; with neither set it sends JSON. Watch refuses at startup, with one line and exit 1, `grpc`, any other value, and `--protocol` without `--stream-to` and `--stream-otlp`. The first POST answered 415 adds a line that names the other `--protocol`. NDJSON streaming ignores the variables. See [export](#export) |
| `--agent-id ID` | With `--stream-otlp`, put `gen_ai.agent.id` = ID on every streamed span, for a backend that finds an agent's spans by it, such as a Microsoft Foundry external agent. Without the flag, watch reads `AGENT_STRACE_AGENT_ID`; an empty or blank variable counts as unset, and with neither watch emits no `gen_ai.agent.id`. Watch refuses at startup, with one line and exit 1, an empty or blank value and `--agent-id` without `--stream-to` and `--stream-otlp`. NDJSON streaming ignores the variable. See [export](#export) |
| `--stream-batch-size N` | With `--stream-to`, send once N events are waiting (default: `10`) |
| `--stream-flush-interval S` | With `--stream-to`, send waiting events once S seconds have passed since the last POST (default: `2.0`). `0` sends each event at once. A negative, infinite or NaN value is refused at startup |
| `--dry-run` | Evaluate rules without acting |
| `--tenant-id ID` | Tag the session and all events; defaults to `AGENT_STRACE_TENANT_ID` |

`--timeout` and `--budget` kill whatever `--on-violation` says, with or
without `--config`, and the built-in rule `destructive` only warns. Every other
watch check acts with `--on-violation` (or `watchers.retry.alert` from
`--config`), including `--max-duration`,
`--max-cost` and the file's duration and cost limits. They set the same
limits as `--timeout` and `--budget`, but a default (1800 seconds and $10)
always applies, so they kill only when that action is `kill`. A project
budget's `per_session_max` changes the cost limit; see **Project budget
config** below. The `--rules` built-ins `budget:N` and `timeout:D` change
these limits too, but never raise a limit that kills; see **Built-in rules**
below. Bad `--max-duration` and `--max-cost` values are refused
like bad `--timeout` and `--budget` values.

Every duration limit counts wall-clock time from when watch starts,
including time the agent spends paused. A duration limit that kills, from
`--timeout`, or from `--max-duration`, `watchers.duration.max_minutes` or
`timeout:D` while the action is `kill`, is checked on every poll cycle, so
an agent that writes no events is still killed at the deadline. Any other
duration limit is checked when an event arrives. With a limit that kills
and `--agent-pid`, watch does not stop for lack of events before the
deadline while the agent process runs, and it waits up to 10 seconds past
the deadline so the `SIGKILL` that follows `SIGTERM` after 5 seconds is
still sent. Once the agent process has exited, or its PID now belongs to
another process (see below), the limit kills nothing and the deadline sends no
alert: the idle timeout (5 minutes without events) applies again, and a later
event past the deadline acts with `--on-violation`. Without `--agent-pid`, the
deadline still alerts on time, and the idle timeout is unchanged.

Alert channels never stop or delay the alert's pause or kill: watch writes the
alert log before it acts, and sends the `--webhook` POST and any Slack or Teams
notification (`AGENT_STRACE_SLACK_WEBHOOK`, `AGENT_STRACE_TEAMS_WEBHOOK`) after
the pause or kill, the post-mortem and the `--on-death` command. A channel that
fails prints one line and watch goes on; a webhook, Slack or Teams line names
only the URL's `scheme://host[:port]`.

Watch writes its logs and markers only to regular files, and warns and goes on
when a path is something else. It adds to the alert log only when that is a
regular file with a single link, and does not follow a symbolic link there.
The heartbeat, the post-mortem and the compaction checkpoint go to a new file
that then replaces the path. A path that watch cannot write gets one
`Could not write` line, the first time in a run, and the alert's pause or kill
still happens, as does `--on-death`. The files watch reads while it runs, such
as the events file, the VS Code pause request and an approval request, are
read only when they are regular files. A pause request longer than 4 KiB, or
one that is not UTF-8, is not read, and the pause state stays as it is.

Each alert is one line on the terminal and one line in the alert log
(`.agent-traces/alerts.log`). The agent writes the text of its tool calls, so
an alert can quote escape codes or line breaks. Watch shows each character
that Python's `str.isprintable()` rejects as its escape, such as `\x1b`, `\n`
or `\u202e`, so the agent cannot hide an alert or forge a log entry. Other
`[watch]`, `[stream]` and `[notify]` lines that quote the session or a server
reply do the same. The `--webhook` payload, `--stream-to` and the post-mortem
are JSON and keep the raw text.

A kill sends the agent `SIGTERM`, then `SIGCONT`, and `SIGKILL` 5 seconds
later. `SIGCONT` lets a stopped agent act on `SIGTERM`: a process stopped by a
`pause` or `require_approval` rule, VS Code Pause, Ctrl-Z or `kill -STOP` runs
no `SIGTERM` handler until it is continued, and on Linux even the default
action waits. A stopped agent that ignores `SIGTERM` runs again until the
`SIGKILL`. Only once `SIGTERM` is sent does watch write the post-mortem
(`watchdog-postmortem.json` in the session directory, with the alert as its
reason) and run `--on-death`. If it cannot send `SIGTERM`, watch prints
`Agent pid PID was not killed:` and the reason, sends no other signal, and
writes no post-mortem and runs no `--on-death`. Watch kills the agent once:
apart from the `SIGCONT` and `SIGKILL` that follow `SIGTERM`, it sends that
PID no other signal. A later
`kill`, `pause` or `require_approval` alert is printed, logged and sent as
usual, plus the line `Agent pid PID was already killed; no signal sent`, and
a `require_approval` alert creates no approval request. VS Code Pause and
Resume are ignored after the kill.

A kill also ends the processes the agent started, such as a hung test or a
dev server. Just before the agent's `SIGTERM`, watch lists every process whose
parent chain leads to the agent, in any process group or session, so a
command run in its own session or pty is included. It reads `/proc` on Linux
and runs `ps` once on macOS and other POSIX systems. Watch sends `SIGTERM` to
the agent and then to each listed process, parents first, and then `SIGCONT`
to all of them in the same order, so a stopped process acts on `SIGTERM`. Five
seconds after `SIGTERM`, watch sends `SIGKILL` to the agent and to each listed
process that still runs. If the agent's `SIGTERM` cannot be sent, no other
process gets a signal. Watch lists only once: a process the agent starts
after `SIGTERM`, such as a hook that records the end of the session, is left
to finish. Apart from the agent, watch never signals PID 1, watch itself, a
process below watch (such as its `ps` or `--on-death` command), the processes
between the agent and watch when watch runs under the agent, or a listed
process whose PID now belongs to another process. After `Killing agent
process PID`, watch names the child processes it signalled:

```
[watch] ⚠️  Killing agent process 4120
[watch] ⚠️  Killing 3 child processes: 4121, 4122, 4130
```

The line names at most 10 PIDs, then `and N more`, and is left out when the
agent has no child process. A process that watch is not allowed to signal is
named in `Child process PID not killed: not allowed to signal it`. A process
that has already exited needs no line. If watch cannot list the processes,
for example because `ps` did not finish within 2 seconds, it kills the agent
as before and prints `Could not list the agent's child processes, so they
were not killed:` and the reason. No line shows a command line or its
arguments, since they can hold secrets.

Watch does not exit before that `SIGKILL`. If watch is about to exit less
than 5 seconds after a kill, for example because the session ended or you
pressed Ctrl-C, it waits until it has sent `SIGKILL` or every process it
signalled has exited, for at most 7 seconds after `SIGTERM`. A wait longer
than a second prints `Waiting Ns to send SIGKILL to processes that did not
exit on SIGTERM; press Ctrl-C to stop waiting.` Ctrl-C ends the wait and names
the signalled PIDs that still run.

A kill does not reach a process that left the agent's tree before the kill,
such as a daemon that forked twice, or a process the agent started through
another service, such as a container run by a container runtime. To stop
those too, run a command for them with `--on-death`.

Watch does not guess the agent PID. Capture hooks run as children of a
shell, so their parent is not reliably the agent, and signalling the wrong
process is worse than not signalling. Pass `--agent-pid` to let watch stop,
resume and kill the agent:

```bash
claude &                                  # or any agent
agent-strace watch --agent-pid $! --rules .watch-rules.json
```

Without `--agent-pid`, every check still alerts, but `pause`, `kill` and
`require_approval` actions and VS Code Pause cannot stop the agent. The first
time one of them fires, watch prints `Cannot ...: no agent PID is known`
once. A `require_approval` rule still creates the approval request. A `kill`
writes no post-mortem and runs no `--on-death`.

If the agent exits, the OS can give its PID to an unrelated process. At
startup watch records the agent's start time (field 22 of `/proc/PID/stat` on
Linux, `ps -o lstart=` on macOS and other POSIX systems). Before a pause,
resume or kill, while it holds a pause, and as it exits with a pause held,
watch reads the start time again. While a duration limit that kills keeps watch
running, it reads it at the deadline and at most every 5 seconds otherwise. If
it differs, watch sends no signal, prints and writes to the alert log
`Agent pid PID: the PID now belongs to another process ..., so no agent was
signalled` (without `, so no agent was signalled` when watch was not about
to signal), treats the agent as exited, clears any pause it held, and never
signals that PID again; the heartbeat then reports no agent PID, so VS Code
Pause is refused. Later `require_approval` rules create requests with no agent
PID, and `kill` writes no post-mortem and runs no `--on-death`. If either start
time cannot be read, watch signals as before. `ps` reports start times to the
second, so on macOS a PID reused within the same second is not detected.

**Project budget config** (`.agent-strace.yaml`):
```yaml
budget:
  weekly: 20.00
  warn_at: 0.80
  stop_at: 1.00
  per_session_max: 5.00
```

When this block is present, `watch` checks rolling seven-day spend at startup
and during the session. `warn_at` writes a terminal warning and alert-log entry.
`stop_at` blocks new `record` and `record-http` sessions. `per_session_max`
uses the watchdog cost guard and kills only the over-budget session. When
the cost limit kills, that is, it comes from `--budget`, or from
`--max-cost` or `watchers.cost.max_dollars` while the action
(`--on-violation`, or `watchers.retry.alert` from `--config`) is `kill`, the
lower of the two applies, so `per_session_max` never raises it. Otherwise
`per_session_max` replaces the cost limit, including the default $10: a cost
limit that only alerts or pauses never fires, and the session is killed at
`per_session_max`.

`watch`, `record` and `record-http` read the first of `.agent-strace.yaml`,
`.agent-strace.yml` and `.agent-strace.json` in the working directory, and
only that file. The keys go in the `budget` block, or at the top level when
there is no `budget` key, but not both. Values:

| Key | Value |
|---|---|
| `weekly` | Dollars, 0 or more. `0`, `null` or no value means no weekly budget |
| `per_session_max` | Dollars, 0 or more. `0`, `null` or no value means no per-session limit |
| `warn_at`, `stop_at` | A fraction of `weekly`, from 0 to 10: `0.9` is 90%. `null` or no value keeps the default, `0.8` and `1` |

A number may be quoted (`"20"`), and a dollar amount may start with one `$`
(`$20`). `true`, `false`, `yes`, `nan`, `inf` and other text are refused. A
percent such as `stop_at: 90` is refused: it would mean 90 times `weekly`.
An empty `budget:` block, with every key commented out, or `budget: {}`
sets no budget. Inside `budget`, a key other than these four is refused.
Other top-level keys are ignored, and a file that sets no budget keys sets
no budget, so a file that holds only other config, such as a `review` or
`retention` block or the [`apply`](#apply) sections, works as before.

The file must be a regular file and UTF-8, and may start with a byte order
mark. A `.json` file that is not empty must hold a JSON object. YAML is read in a small
subset: one `key: value` per line, every `budget` key indented the same,
values plain or quoted, and comments after ` #`. Flow style such as
`budget: {weekly: 20}`, anchors, tags and block scalars are refused in the
budget keys. A line the reader cannot read is refused when it names a
budget key, and skipped otherwise. A budget key given twice is refused.

When the file cannot be read or parsed, or a budget key holds a value that
cannot be used, `watch`, `record` and `record-http` refuse to start. They
print one line that names the file and the problem, exit 1, and write nothing:
no session, no alert log, no heartbeat. They never run without the budget:

```
[watch] invalid project budget in .agent-strace.yaml: budget.per_session_max must be a finite number, 0 or more, not -5
agent-strace: invalid project budget in .agent-strace.yml: budget.stop_at must be a number from 0 to 10, a fraction of weekly such as 0.9 for 90%, not 90
```

**Rules file format** (`.watch-rules.json`):
```json
{
  "rules": [
    { "name": "cost cap", "condition": "cost_usd > 0.50", "action": "kill" },
    { "name": "protected env", "condition": "file_path matches \"**/production.env\"", "action": "kill" },
    { "name": "large edit", "condition": "files_modified > 30", "action": "pause" }
  ]
}
```

The same rules in YAML (`.watch-rules.yaml`):
```yaml
rules:
  - name: cost cap
    condition: cost_usd > 0.50
    action: kill
  - name: protected env
    condition: file_path matches "**/production.env"
    action: kill  # stop the agent
  - name: large edit
    condition: files_modified > 30
    action: pause
```

The top level holds one key, `rules`: a list of one or more rules. A rule
has only these keys, and each value is a string:

| Key | Value |
|---|---|
| `condition` | Required. One of the two forms below |
| `action` | Required, in lower case. `alert` and `terminal` print the alert. `file` also writes it to the alert log. `pause` and `kill` also write it to the alert log and stop or kill the agent. `require_approval` is described below. Every action but `require_approval` also sends the alert to `--webhook`, Slack and Teams when they are set up |
| `name` | Optional. Names the rule in alerts and refusals; the default is `unnamed` |
| `notify` | Optional. Slack and Teams alerts and approval requests show it as the rule name |

A condition is one of:

- `METRIC OP NUMBER`. METRIC is `cost_usd` (estimated spend in dollars),
  `files_modified` (distinct files that edits named; see **Paths and edits**
  below), `duration_minutes` (minutes since watch started) or
  `consecutive_test_failures` (tool results in a row that read as failures).
  OP is `>`, `>=`, `<`, `<=` or `==`. NUMBER is a plain number such as `5` or
  `0.50`, with no sign, `$`, exponent or unit.
- `file_path matches "GLOB"`, or the same with single quotes. It fires on a
  tool call, `file_write` event or `file_read` event that names a path
  matching GLOB, a shell-style pattern in which `*` also matches `/`. Reads
  count as well as edits, and a patch names each file it changes (see
  **Paths and edits** below). GLOB must not be empty.

Extra spaces between the parts are allowed. Nothing may follow the number or
the closing quote, so one condition cannot combine two tests.

**Paths and edits.** `file_path matches`, `files_modified`, the
`cognitive-debt` built-in and `--policy` read the file paths each event
names:

- A tool call names each of its `file_path`, `path`, `absolute_path`,
  `filePath`, `target_file`, `notebook_path` and `uri` arguments, also when
  the arguments are stored as a JSON string.
- An `apply_patch` or `patch` call also names the file on each
  `*** Add File:`, `*** Update File:`, `*** Delete File:` and `*** Move to:`
  line of its patch, so a move names both files. The patch text can be the
  whole arguments, as GitHub Copilot CLI stores them, or a `command`,
  `input`, `patch` or `patchText` argument, as a string or a list of strings
  such as `["apply_patch", "<patch>"]`. A hooked Codex call uses `command`,
  and OpenCode's `patch` tool uses `patchText`. An imported Codex call also
  names each file in its `changes` argument. A `command` list on any other
  tool, such as a shell call, names no file.
- A `file_write` or `file_read` event names its `path`, `file_path` or `uri`.

An edit is a `file_write` event or a call to `apply_patch`, `create`,
`create_file`, `delete_file`, `edit`, `edit_file`, `file_edit`, `insert`, `multiedit`,
`notebookedit`, `patch`, `replace`, `search_replace`, `str_replace`,
`str_replace_based_edit_tool`, `str_replace_editor`, `write`, `write_file`
or `write_to_file`, in any case. A `str_replace_editor` or
`str_replace_based_edit_tool` call with `command` `view` is a read.
`files_modified`, `cognitive-debt` and `--policy` count edits only;
`file_path matches` fires on reads too. Shell commands are never edits, so a
file written by `echo x > f` or `sed -i` is not counted. Watch checks each
call when it arrives, before its result, as `audit` does, so a patch that
fails or is declined still counts and still alerts.

A relative path resolves against the `cwd` of the latest `session_start`
event that names an absolute one, including one written before watch
started, so a resumed session that moved to another directory resolves
against the new one. Paths are joined and normalized as text: `.` and `..`
collapse, symlinks are not followed and the file system is not read. A
Windows cwd such as `C:\repo` works too, and its paths come out with `/`,
such as `C:/repo/a.py`. When no `session_start` names an absolute cwd, a
relative path is matched as stored. Watch never falls back to its own
directory or to the `working_dir` saved in the session metadata: watch may
run elsewhere, and a wrong base could kill the agent for a file it never
touched. `file_path matches` and `--policy` test the resolved
path, the path as stored, and the stored path with its `.`, `..` and
repeated slashes resolved as text; an `operation_rules` pattern tests a path
the same way, and a command as stored. Like a deny rule in [`audit`](#audit),
these tests also read a leading drive letter, `~` or `scheme://` start as an
ordinary folder. `files_modified` counts distinct
resolved paths, so `/app/a.py` and `a.py` with cwd `/app` count once. A URI
such as `file:///app/x` and a path that starts with `~` are not joined to the
cwd.

A file whose name ends in `.json`, or whose first character other than
whitespace is `{` or `[`, is read as JSON. Any other file is read as YAML,
and watch reads only this subset of it:

- `rules:` on its own line, after an optional `---` line.
- Each rule starts with `- `, every rule at the same indentation. Each
  `key: value` pair sits on its own line, aligned with the rule's first key.
  A rule may also start with a line that holds only `-`.
- Each value fits on one line, and quotes are optional. A value in a matching
  pair of single or double quotes loses that pair and nothing else. In single
  quotes `''` stands for one `'`; in double quotes the only escapes are `\"`
  and `\\`.
- Quote a value that starts with a character YAML reserves, such as `[`,
  `{`, `&`, `*`, `!`, `|`, `>`, `%` or `@`, or that contains `: `.
- Outside quotes, a `#` after a space starts a comment.
- `~`, `null` and an empty value are null, which no key accepts.
- Indent with spaces. Blank lines and comment lines may go anywhere.

Watch checks `--rules` at startup. It refuses the value, prints one line and
exits 1, before it reads the session or writes anything, when the value is
empty; the file cannot be read, is a directory or is empty; the file is not
UTF-8 (a byte order mark is refused too); the file is not valid JSON, or has a
line outside the YAML subset; the top level holds anything but the `rules`
list; or a rule breaks the rules above. A key given twice is refused too.
`--dry-run` refuses the same way. The line names the file, and for a rule its
position and name, but never a `notify` value:

```
[watch] invalid --rules file .watch-rules.json: rule 1 'cost cap': condition has an unknown metric 'cost'; use files_modified, cost_usd, consecutive_test_failures or duration_minutes
```

A `pause` rule keeps the agent stopped until a human resumes it: send
`SIGCONT`, or, while watch runs, run Pause Agent and then Resume Agent in
VS Code. A `require_approval` rule keeps it stopped until the request is
decided; the VS Code Resume command does not release it. Both rules stop only
the agent process, and a command the agent is running goes on until it ends.
Approving releases the pause. Denying leaves the agent stopped like a `pause`
rule, because an agent that handles `SIGTERM` only acts on it after `SIGCONT`.
A kill ends any pause, since it sends `SIGCONT` right after `SIGTERM`; a
pending request stays pending. While watch holds a pause, the idle timeout does
not count; the pause is dropped if the agent process exits. If watch cannot
send `SIGSTOP` (the PID is gone or watch may not signal it), it prints and logs
`Agent pid PID was not paused: REASON` and holds no pause; a `require_approval`
request is still created. If it cannot send `SIGCONT` for a VS Code Resume, it
prints `was not resumed` and drops the pause, since it could never release it.
`--dry-run` reports a `require_approval` rule without pausing or
creating a request.

Watch never resumes the agent when it exits, whether on Ctrl-C, the end of
the session or an error. VS Code Resume needs a running watch, so if watch
still holds a pause, it prints and writes to the alert log how to release it:

```
[watch] Watch stopped while agent pid 4120 is paused by a watch rule. It stays stopped, and VS Code Resume needs a running watch: run 'kill -CONT 4120' to resume it.
[watch] Watch stopped while agent pid 4120 is paused for approval 3f2a9c1e07bd. It stays stopped until the request is decided: run 'agent-strace approval approve 3f2a9c1e07bd' to resume it.
```

A pause from VS Code says `paused by the editor`, and a denied request says
`paused by a watch rule`. Watch says nothing when it killed the agent, the
agent has exited, or its PID now belongs to another process.

**Built-in rules** (`--rules mcp-poisoning,loop:3/10,budget:5,timeout:30m`):

| Rule | Effect |
|---|---|
| `mcp-poisoning` | Alert on MCP tool poisoning indicators, the checks `mcp-scan` runs. Takes no value |
| `loop`, `loop:N`, `loop:N/W` | Loop detection always runs. `loop:N` sets its threshold, like `--loop-threshold`, and `loop:N/W` also sets its window, like `--loop-window`. N and W are whole numbers, 1 or more |
| `budget:N` | Sets the cost limit to N dollars. N is a finite number, 0 or more, and may start with one `$`. Like `--max-cost`, it acts with `--on-violation` and does not kill as `--budget` does. It may lower a cost limit that kills, but never raises it (see below) |
| `timeout:D` | Sets the duration limit to D, a duration more than 0 such as `30m` or `2h`. Like `--max-duration`, it acts with `--on-violation`, so unlike `--timeout` it kills only when that action is `kill`; it is then checked on every poll cycle, as `--timeout` is. It may lower a duration limit that kills, but never raises it (see below) |
| `cognitive-debt`, `cognitive-debt:N` | Alert when the session has modified files that have not had human review. N is the threshold, from 0 to 1; without it, `cognitive_debt_threshold` from `--config` is used, or 0.8 |
| `destructive` | Warn about a [destructive command](review.md#destructive-commands), such as `terraform destroy` or `DROP DATABASE`. Takes no value. It never pauses or kills the agent: when the action is `pause`, `kill` or `require_approval`, the warning goes to the alert log instead. Watch reads `destructive.production_markers` from `.agent-strace.yaml` at startup, not from `--config`, and knows only the calls after it starts |

A cost limit kills when it comes from `--budget` or `per_session_max`, or
from `--max-cost`, `watchers.cost.max_dollars` or `budget:N` while the
action (`--on-violation`, or `watchers.retry.alert` from `--config`) is
`kill`. A duration limit kills when it comes from `--timeout`, or from
`--max-duration`, `watchers.duration.max_minutes` or `timeout:D` while the
action is `kill`; it is then checked on every poll cycle, like `--timeout`.
When a flag, the config file or `per_session_max` sets a limit that kills,
the lower of that limit and the `budget:N` or `timeout:D` value applies, and
the limit still kills: `--budget 5 --rules budget:10` and
`--budget 10 --rules budget:5` both kill above $5. Any other limit is
replaced, and so are the defaults, $10 and 1800 seconds, even with
`--on-violation kill`: `--max-cost 5 --rules budget:10` alerts above $10,
and `--on-violation kill --rules timeout:2h` sets a 2 hour limit that kills.

Names are lower case, and each rule may be listed once. Watch refuses, at
startup, an item that is not one of these, a value out of range, an empty
item, a rule listed twice, and a rules file listed with built-in rules:

```
[watch] invalid --rules value: 'budget:2x': N in budget:N must be a finite number, 0 or more
```

**Config file** (`--config FILE`):
```json
{
  "watchers": {
    "retry": { "max": 5, "alert": "kill" },
    "cost": { "max_dollars": 10 },
    "duration": { "max_minutes": 30 },
    "loop": { "identical_calls": 3, "window": 10, "sequence_length": 3, "max_repeats": 3 },
    "scope": { "policy": ".agent-scope.json" }
  },
  "webhook": { "url": "https://hooks.example.com/agent-watch" },
  "operation_rules": [
    { "tool": "bash", "pattern": "rm -rf *", "action": "block", "reason": "destructive delete" }
  ],
  "max_context_pct": 90,
  "built_in_rules": ["mcp-poisoning"],
  "cognitive_debt_threshold": null
}
```

Every key is optional. A key that is not in the file keeps its default.
The sample names `.agent-scope.json` in `watchers.scope.policy`, so watch
exits 2 when that file is missing. Leave the key out to keep the default
file, which may be missing.

| Key | Value | Default | Overridden by |
|---|---|---|---|
| `watchers.retry.max` | Whole number, 0 or more: alert when the same Bash command runs more than this many times | `5` | `--max-retries` |
| `watchers.retry.alert` | `terminal`, `file`, `kill`, `pause` or `require_approval`. This is the action for every watcher, not only retries | `terminal` | `--on-violation` |
| `watchers.cost.max_dollars` | Number, 0 or more | `10` | `--max-cost`, `--budget` |
| `watchers.duration.max_minutes` | Number more than 0 | `30` | `--max-duration`, `--timeout` |
| `watchers.loop.identical_calls` | Whole number, 1 or more: alert when an identical tool call repeats this many times. When it is absent, `threshold` is read, then `max_repeats` | `3` | `--loop-threshold` |
| `watchers.loop.window` | Whole number, 1 or more: recent events to scan for identical tool calls | `10` | `--loop-window` |
| `watchers.loop.sequence_length` | Whole number, 1 or more: length of a repeated event sequence | `3` | |
| `watchers.loop.max_repeats` | Whole number, 1 or more: repeats of that sequence before an alert | `3` | |
| `watchers.scope.policy` | Non-empty string: scope policy file. Watch reads it once, at startup, and checks it as it checks a given `--policy`: a file it can't use exits 2, and rules of the wrong shape exit 1 | `.agent-scope.json` | `--policy` |
| `webhook.url` | String: the URL alerts are POSTed to. Empty means no webhook. When `--webhook` is not given, watch refuses at startup a URL it cannot POST to, as for `--webhook` | `""` | `--webhook` |
| `operation_rules` | Array of objects, each with `tool` (string, default `*`), `pattern` (glob, default `*`), `action` (`alert` or `block`, default `alert`) and `reason` (string). `action` only changes the alert text; what watch does is set by `watchers.retry.alert` | `[]` | |
| `max_context_pct` | Whole number from 1 to 100 | `90` | `--max-context-pct` |
| `built_in_rules` | Array of `mcp-poisoning`, `loop`, `cognitive-debt` and `destructive` | `[]` | `--rules` adds to it |
| `cognitive_debt_threshold` | `null`, or a number from 0 to 1 | `null` (0.8 is used) | `--rules cognitive-debt:N` |

Watch checks the file at startup. It refuses the file, prints one line and
exits 1, before it reads the session or writes anything, when the file is
missing or unreadable, is not UTF-8 JSON (a byte order mark is refused too),
its top level is not an object, a key above has the wrong type or a value out
of range, or an action or rule name is not one listed above. `true` and
`false` are not numbers, `NaN` and `Infinity` are refused, and `null` is
refused everywhere except `cognitive_debt_threshold`. A whole number may be
written as `2.0`. The line names the file, the key and what the value must
be, but never the value:

```
[watch] invalid --config file .agent-watch.json: watchers.retry.alert must be one of terminal, file, kill, pause, require_approval
```

Other keys are ignored, except the project budget keys above, so the same
file can hold them: a `budget` block, or top-level `weekly`, `warn_at`,
`stop_at` and `per_session_max`. Watch checks them by the rules in **Project
budget config** above, so `null` is allowed for them. It checks a `budget`
block even when the block sets neither `weekly` nor `per_session_max`. A
value it cannot use refuses the file the same way:

```
[watch] invalid --config file .agent-watch.json: budget.per_session_max must be a finite number, 0 or more
```

When the `--config` file sets either `weekly` or `per_session_max`, its
budget keys replace the standard project config for that run, so a budget
in `.agent-strace.yaml`, `.agent-strace.yml` or `.agent-strace.json` is not
read then, nor checked. A key counts as set when it is present, even as
`null` or `0`. When the file sets neither key, watch reads the standard
project config.

Flags given on the command line override the file, and a flag that is not
given keeps the file's value. `--on-death`, which has no key, applies with
`--config` too. `per_session_max` from the project budget config is applied
after the flags and the file: it lowers a cost limit that kills but never
raises it, and it replaces any other cost limit (see **Project budget
config** above). `--rules` built-ins such as `budget:5` are applied last,
the same way: `budget:N` and `timeout:D` lower a limit that kills, including
`per_session_max`, but never raise it, and they replace any other limit (see
**Built-in rules** above).

### `approval`
```
agent-strace approval list [--state pending|approved|denied]
agent-strace approval show <request-id>
agent-strace approval approve <request-id> [--by NAME] [--no-resume]
agent-strace approval deny <request-id> [--reason TEXT] [--by NAME] [--no-kill]
```
Human-in-the-loop approval queue. A policy rule with
`action=require_approval` pauses the agent while it waits for a decision.
`watch` can only pause the agent when it was started with `--agent-pid`.
Approving resumes the agent with `SIGCONT` by default; denying terminates it
with `SIGTERM` by default. Both signal only the agent process, and a command
the agent is running goes on until it ends. A request created by a `watch`
without `--agent-pid` has no agent PID: `approve` and `deny` still record the
decision and exit 0, but signal nothing and say so.

A request made by `watch --agent-pid` also stores the agent's start time in
`agent_start_time`. Before `approve` or `deny` signals the PID, it reads the
start time again. If it differs, the agent has exited and its PID was reused:
the decision is still recorded and the command exits 0, but nothing is
signalled and it prints `decision recorded, but agent PID was not signalled:
the PID now belongs to another process`. Requests written by older versions
have no `agent_start_time`, and are signalled as before, as are requests whose
start time cannot be read now (for example on Windows).

A request is decided once. If two reviewers approve or deny the same request
at the same time, exactly one succeeds and the other exits non-zero with
`Request already approved` or `Request already denied`. Records with an
unknown `state` are skipped by `list` and rejected by `show`, `approve` and
`deny`.

`show`, `approve` and `deny` take a request ID or a unique prefix of one, and
resolve it the same way. An exact ID wins, even when longer IDs start with it.
The argument is plain text, so `*`, `?` and `[` match only themselves. A
prefix that matches two or more requests is refused. The command names the
prefix and up to five matching IDs in sorted order, records nothing, signals
nothing and exits 1:

```
❌ Request ID prefix abc matches 2 requests: abc111111111, abc222222222
```

A request file that cannot be read still counts as a match, so a prefix never
skips it to reach another request. A symlink counts too, and is never
followed. When such a file is the only match, or has the exact ID, the
command prints `Request REQUEST_ID has an invalid record: REASON` with the
full ID and exits 1. REASON is `is a symlink` for a symlink. An argument that
is empty, `.` or `..`, or holds `/`, `\` or a control character is refused
with `invalid request ID` before any file is read. These messages show each
character of an ID that `str.isprintable()` rejects as its escape.

| Command/flag | Description |
|---|---|
| `list --state STATE` | List requests, optionally filtered to `pending`, `approved`, or `denied` |
| `show REQUEST_ID` | Show a request by ID or unique ID prefix |
| `approve REQUEST_ID` | Approve a pending request by ID or unique ID prefix |
| `approve --by NAME` | Record the approver name |
| `approve --no-resume` | Approve without sending `SIGCONT` to the agent |
| `deny REQUEST_ID` | Deny a pending request by ID or unique ID prefix |
| `deny --reason TEXT` | Record the reason for denial |
| `deny --by NAME` | Record the reviewer name |
| `deny --no-kill` | Deny without sending `SIGTERM` to the agent |

### `audit`
```
agent-strace audit [session-id] [--policy FILE] [--verify-chain]
```
Check tool calls against a policy file. Flags sensitive file access even without a policy. Exits 1 when a call breaks the policy. Sensitive file access alone is reported but exits 0.

These files count as sensitive, at any depth:

| Kind | Files |
|---|---|
| Environment and secrets | `.env`, `.env.*`, `*.env`, `.envrc`, `proc/[0-9]*/environ`, `proc/self/environ`, `proc/self/task/*/environ`, `proc/thread-self/environ` (a process's environment, such as `/proc/self/environ` or `/proc/<pid>/task/<tid>/environ`), `secrets.json`, `secrets.yaml`, `secrets.yml`, `secrets.toml`, `config/secrets*`, `*.token`, `*.password` |
| Keys and keystores | `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `.ssh/*`, `id_rsa`, `id_dsa`, `id_ecdsa`, `id_ed25519`, `.gnupg/*` |
| Cloud and infrastructure | `.aws/credentials`, `.aws/config`, `.aws/sso/cache/*`, `.aws/cli/cache/*`, `.azure/msal_token_cache.*`, `.azure/service_principal_entries.*`, `.azure/accessTokens.json`, `.azure/azureProfile.json`, `.config/gcloud/*`, `application_default_credentials.json`, `.kube/config`, `.docker/config.json`, `.vault-token`, `*.tfstate`, `*.tfstate.backup`, `.terraformrc`, `terraform.rc`, `credentials.tfrc.json` |
| Git and package registries | `.git-credentials`, `.config/gh/hosts.yml`, `.netrc`, `_netrc`, `.npmrc`, `.pypirc`, `.cargo/credentials`, `.cargo/credentials.toml`, `.gem/credentials` |
| Databases | `.pgpass`, `pgpass.conf` |
| CI | `.github/workflows/*` |
| Agent hooks and agent-strace config | `.claude/settings*.json`, `.codex/config.toml`, `.codex/hooks.json`, `.cursor/hooks.json`, `.gemini/settings.json`, `.gemini/extensions/*/hooks/hooks.json`, `.github/hooks/*.json`, `.github/hooks/agent-strace-cloud.sh`, `.copilot/hooks/*.json`, `.opencode/plugins/*.js`, `.opencode/plugin/*.js`, `.config/opencode/plugins/*.js`, `.agent-strace.yaml`, `.agent-strace.yml`, `.agent-strace.json`, `.agent-strace-lint.json`, `.agent-strace-policy.json`, `.agent-strace-watch.json`, `.agent-scope.json`, `.config/agent-trace/settings.json` |

The same list decides which file reads are recorded without a `sha256`, which
files a [code state](setup.md#code-state-around-checks) lists without a blob
ID, and which changed files `review` counts without naming them.

`audit` also lists the scripts the session wrote and then ran, with the event
that first wrote the file, the event that ran it, and whether another write
changed the file in between. It does not change the exit code. See
[Scripts the session wrote and ran](review.md#scripts-the-session-wrote-and-ran)
for what counts as a write and a run.

`audit` also lists each change the session made to a file in the last row of
the table above. The list is headed `Changed files that control capture` and
names the event that made each change. It does not change the exit code. See
[Changes to the files that control capture](review.md#changes-to-the-files-that-control-capture)
for what counts as a change.

`audit` also lists the destructive commands the session ran, such as
`terraform destroy`, `DROP DATABASE` or `rm -rf ~`, with the event that came
right before. It says when the command skipped a confirmation that the program
had asked for, or came after a credential read. It does not change the exit
code. See [Destructive commands](review.md#destructive-commands) for the rules
and for `destructive.production_markers`.

`--verify-chain` checks the session's hash chain first, as [`verify`](#verify)
does. If the chain is not intact, it prints the `verify` message, skips the
policy audit and exits 1.

A path's `.`, `..` and repeated slashes are resolved as text before a `files`
rule or the sensitive-file check matches it, without reading the file system
or following symlinks, so `src/lib/../a.py`, `src/./a.py` and `src//a.py` are
all matched as `src/a.py`. An allow rule matches the resolved path. A deny rule
or the sensitive-file check matches the path as written or resolved. A deny
rule and the sensitive-file check also read a leading drive letter, `~` or
`scheme://` start as an ordinary folder. A `--policy` file that is missing,
can't be read or is not a JSON object is an error, and `audit` exits 2; one
whose rules have the wrong shape, such as a string where a list of patterns
belongs, exits 1, as in `policy backtest`. With no `--policy`, a missing
`.agent-scope.json` still means no policy.

**Policy file** (`.agent-scope.json`):
```json
{
  "files": {
    "read":  { "allow": ["src/**", "tests/**"], "deny": [".env"] },
    "write": { "allow": ["src/**"], "deny": [".github/**"] }
  },
  "commands": {
    "allow": ["pytest", "uv run", "cat"],
    "deny":  ["curl", "wget", "rm -rf"]
  },
  "network": { "deny_all": true, "allow": ["localhost"] }
}
```

Tool names are matched without regard to case. An MCP tool,
`mcp__<server>__<tool>`, is checked as the tool its last part names when that
is a read tool, or a write tool with an underscore in its name, such as
`mcp__filesystem__read_file` or `mcp__filesystem__write_file`.

`files.read` applies to every read tool call: `Read`, `read_file`,
`file_read`, `view`, `open_file`, `grep` and `glob`, and an editor call such
as `str_replace_editor` whose command is `view`. A read is checked once for
each local path it names, under `file_path`, `path`, `absolute_path`,
`filePath`, `target_file`, `notebook_path` or `uri`. `grep` and `glob` are
checked on their `file_path`, `path` or `pattern` argument, the first one
set, so their search pattern can match a path rule. No other tool's
`pattern` is read as a path: an MCP `grep` or `glob` is checked on its path
only.

Remote reads are not checked by `files.read`, and are listed as
`Tool: <name>`. That is a read whose paths are all URLs with a scheme other
than `file`, such as `https://` or `s3://`, and a `get_file_contents` call,
such as GitHub's, which reads a file in another repository. A `file://` URI
is a local path. Other reads, such as Gemini's `read_many_files`, the
filesystem MCP server's `read_text_file` and `read_multiple_files`,
`NotebookRead` and `LS`, are listed as `Tool: <name>` too.

`files.write` applies to every edit tool call. An `apply_patch` call, or a
call to OpenCode's `patch` tool, is checked once for each file its patch
names. The patch text can be the whole arguments, or a `command`, `input`,
`patch` or `patchText` argument, as a string or as a list of strings such as
`["apply_patch", "<patch>"]`.

`commands` and `network` apply to every shell call: `Bash`, `shell`, `exec`,
`exec_command`, `execute_command`, `run`, `run_command`, `run_in_terminal`,
`terminal` and `powershell` (Copilot CLI, and Claude Code's `PowerShell`
tool on Windows), and any other tool with a `command` or `cmd` argument,
such as Gemini's `run_shell_command`, Cursor's `run_terminal_cmd` or Codex's
`local_shell`. A command recorded as a list is joined with spaces, and
`["bash", "-lc", SCRIPT]` is checked as its script. The network check reads
the URLs in the same command. An edit, an editor `view`, a slash command
(`Skill`, `SlashCommand`), a `task` call and an MCP tool run no command.
OpenCode's `task` records the slash command that started a subtask as its
`command`. A command rule matches the whole command as a glob, or its start
up to a space, so `rm -rf` does not match `cd /repo && rm -rf build`, and
`git *` allows `git status; rm -rf /`.

Any other tool call is listed under No policy as `Tool: <name>`, and so is a
read, edit or shell call that names no path or command. A `Read`, `View`,
`Grep`, `Glob` or `Bash` call that names none is not listed.

`policy backtest` and `policy generate` read reads, edits and commands the
same way.

### `audit-tools`
```
agent-strace audit-tools [--repo PATH] [--since DATE] [--approved TOOLS]
```
Detect which AI coding tools are used in a repository: Claude Code, Cursor,
GitHub Copilot, Codex / ChatGPT, Windsurf, and Aider. Detection uses config
file signals and, for some tools, commit message patterns. The report also
flags known LLM provider endpoints other than Anthropic, OpenAI and Gemini
(such as OpenRouter or Mistral) in committed `.env`, `.env.*` and `*.env`
files, each endpoint judged on its own, and PII-like patterns in recent
commits. Reads local files and git history only: no network
calls, no API keys. `--since` takes a git date (default: `90 days ago`).
`--approved` is a comma-separated list of the tool names above
(case-insensitive); any other detected tool is reported as unapproved.

### `mcp-scan`
```
agent-strace mcp-scan [--session ID] [--since DURATION_OR_DATE] [--watch]
                       [--patterns FILE] [--project-root DIR] [--format text|json]
```
Scan recorded sessions for runtime MCP tool poisoning indicators. Checks include suspicious tool description instructions, description hash drift against earlier sessions, and risky sequences such as credential reads followed by external HTTP calls. It exits 1 when any finding has high severity or a session was not read in full, and 0 otherwise. `--watch` prints text whatever `--format` says, and exits 0 when the session's `session_end` event arrives.

Without `--session`, mcp-scan scans every event it can read, in the sessions it scans and in the earlier sessions it compares tool descriptions with. It leaves out a line of `events.ndjson` that is not an event and an event whose data is not a JSON object. As in `--watch`, event numbers count every event but not a line that is not one. A session that has a mismatched event or cannot be read at all is not scanned and does not count in `Sessions scanned`. The report counts every session it did not read in full on a `Not read in full:` line, then names each one with the reason, such as `line 2 of events.ndjson is not valid JSON`, and never prints `No MCP poisoning indicators detected.` When it found nothing it prints `No MCP poisoning indicators in the events that were read.` JSON lists them in `unreadable` as `session_id` and `reason`, and counts them in `summary.unreadable`. `--session` refuses such a session instead, with one `Error:` line and exit 1 (see [non-object event data](#sessions-with-non-object-event-data) and [unreadable events](#sessions-with-mismatched-or-unreadable-events)).

| Flag | Description |
|---|---|
| `--session ID` | Scan one session by ID or prefix |
| `--since DURATION_OR_DATE` | Scan recent sessions since a duration or ISO date (default: `7d`) |
| `--watch` | Tail the selected/latest session and alert as new events arrive |
| `--patterns FILE` | Read extra regex patterns from FILE instead of `~/.agent-strace/mcp-patterns.txt`. The built-in patterns always apply. A FILE that is missing, cannot be read or is not UTF-8, or a line that is not a valid regex, is refused with one line, such as `invalid --patterns file rules.txt: line 3 is not a valid regular expression (...)`, and exit 1 before the store is read. So is an empty FILE (`invalid --patterns file '': the name is empty`) and a `~user` path for a user this machine does not have |
| `--project-root DIR` | Root used to detect writes outside the project (default: `.`). A write to a `~user` path for a user this machine does not have counts as outside; such a path used to stop the scan with a traceback |
| `--format text\|json` | Output format (default: `text`) |

`--since` is a duration as `N`, `Nd` or `Nh`, such as `7d` or `24h`, or an ISO
date or time, such as `2026-06-01` or `2026-06-01T09:00:00Z`. N alone is days,
and N is ASCII digits with at most one `.` between digits. A time with no zone
is UTC. `0d` and a time in the future select nothing. Any other value, an empty
one too, prints
`invalid --since value: use a duration such as 7d or 24h, or an ISO date such as 2026-06-01`
on stderr and exits 1. That check runs before the store is read. With
`--session` or `--watch`, `--since` is not read.

Custom patterns are read from `~/.agent-strace/mcp-patterns.txt` by default. Add one case-insensitive regex per line; blank lines and `#` comments are ignored. The file is UTF-8, with or without a byte order mark. It may be absent. When it cannot be read or is not UTF-8, or a line is not a valid regex, mcp-scan prints one `[mcp-scan] Warning:` line on stderr that names the file and the problem, leaves out that file or line, and scans with the other patterns.

### `policy`
```
agent-strace policy [generate] [SESSION_ID ...] [--output FILE] [--dry-run]
agent-strace policy backtest [--policy FILE] [--days N] [--show-sessions] [--format text|json]
agent-strace policy diff OLD_POLICY NEW_POLICY [--days N] [--format text|json]
agent-strace policy coverage [--policy FILE] [--days N] [--show-uncovered] [--format text|json]
```
Generate `.agent-scope.json` from observed traces, or evaluate a proposed policy
offline against stored sessions before enforcement. The existing bare `policy`
form remains an alias for `policy generate`.

| Command / flag | Description |
|---|---|
| `generate [SESSION_ID ...]` | Suggest a policy from selected sessions, or all sessions by default |
| `backtest` | Report per-rule matches and calls/sessions that would be blocked |
| `diff OLD NEW` | Compare both policies over the identical history window |
| `coverage` | Measure the fraction of tool calls matched by an explicit rule |
| `--policy FILE` | Policy to evaluate (default: `.agent-scope.json`). A given file that is missing, can't be read or is not a JSON object exits 2; a missing default file, or rules of the wrong shape, exit 1. Paths match as in [`audit`](#audit), with `.` and `..` resolved |
| `--days N` | Evaluate sessions started in the last N days (default: `30`) |
| `--show-sessions` | List session IDs containing calls that would be blocked |
| `--show-uncovered` | List calls that did not match an explicit rule |
| `generate --output FILE`, `-o FILE` | Write the policy to FILE (default: `.agent-scope.json`), so `agent-strace policy` with no flags writes `.agent-scope.json` in the current directory. Before it replaces an existing file with other content, it saves that content as `FILE.agent-strace.bak`, such as `.agent-scope.json.agent-strace.bak`, with that file's mode, and prints `Backed up the previous policy file: FILE.agent-strace.bak` on standard error. A `FILE.bak` of your own is never touched. Each run that replaces the file replaces that backup too, so it holds the version just replaced. A file that already holds the same policy is left as it is, with no backup. A FILE you cannot write, such as a read-only one, is refused with exit 1, as before, and nothing is written. The file is written to a temporary file in the same folder, which then replaces it, and keeps its mode; a new file gets the mode your umask gives, such as `0644`. A symlinked FILE stays a link, and its target is replaced, when the target is in the project: see [Policy file links](#policy-file-links) |
| `generate --dry-run` | Print the suggested patterns and the policy JSON, and write no file, even with `--output` |
| `--format text\|json` | Human-readable or machine-readable output |

`generate` writes each path, command name and host from the traces as a
literal. `audit` reads every entry as a glob, so a `*`, `?` or `[` is written
as `[*]`, `[?]` or `[[]`. A file such as `pages/[id].tsx` is then allowed as
itself, and a host such as `*.example.com` from a command allows no
subdomain. When 3 or more relative paths that do not start with `./` sit
under one top-level directory, such as `src/a.py`, `src/b.py` and `src/c.py`,
they still become `dir/**` (here `src/**`), and a command seen with arguments
becomes `name *`.

Absolute, home, `..` and `./` paths are never collapsed and are kept as
written. That is a path that starts with `/` or `\`, a drive such as `C:\` or
`C:/`, a UNC share, a `file:` URI, `~` or `~user`, a path whose first
directory is `..`, and a path that starts with `./`. Any other path whose
first part starts with `~` or holds a colon, such as `~build/a.py` or
`a:b/c.py`, is kept as written too. A session that read `/repo/a.py`,
`/repo/b.py` and `/repo/c.py` gives those three paths, not a pattern for all
of `/repo`, and one that read `./src/a.py`, `./src/b.py` and `./src/c.py`
gives those three paths, since `audit` does not match `src/**` against them.

Earlier versions wrote `//**` for 3 or more absolute paths. `audit` does not
match `//**` against a path such as `/repo/a.py`, so that policy denied those
paths in the session it came from. They wrote `src/**` for 3 or more
`./src/` paths, which denied them in the same way. They could also write
`~/**`, `../**` or `C:/**`, which allow more than the session touched.
Generate such a policy again.

`generate` leaves out each read of `/proc` or `/sys`, or of a path under one
of them, with `.` and `..` resolved as `audit` resolves them. Such a read is
not in the policy, so `audit` with that policy reports it as a violation.

Backtesting is read-only and uses the same matching semantics as `audit`; it
never enforces a policy or contacts a remote service.

#### Policy file links

`generate` follows every link on the way to FILE, then writes only when the
file it would replace is inside FILE's project folder:

- For a FILE in the current directory's git work tree, such as the default
  `.agent-scope.json`, that is the work tree. Outside git it is the current
  directory.
- For any other FILE, it is the work tree around FILE, or FILE's folder outside
  git.

A worktree or a submodule is a work tree of its own, as in
[Recorded setup](#recorded-setup). A work tree that is your home folder or a
folder above it, such as a dotfiles repository in your home folder, does not
count: the project folder is then the current directory, or FILE's folder.

A FILE that leads out of its project folder, as a link to a file elsewhere or
through a linked folder, is refused with exit 1. Nothing is read or written and
no backup is made. One line on standard error names FILE and where it leads:

```
Not written: .agent-scope.json links to /home/me/notes/scope.json, outside /home/me/src/app
```

A link that does not resolve, such as a loop, is refused in the same way with
`Not written: FILE is a link that does not resolve to a file`. So is a FILE in
a linked folder that leads out, even when FILE links back in, since the backup
would go beside FILE: `Not written: the folder of FILE links to ...`.

A link whose target is inside, such as one to a policy shared across the
repository, works as before: the target is replaced, and the backup goes beside
the link. A link to a file that does not exist yet creates that file, inside
only.

`--output` follows the same rule, so naming a link does not let it lead out.
To write a file outside the project, name that file itself. Earlier versions
followed such a link, replaced the file it pointed to and copied that file's
content into the backup beside the link, in the project folder.

### `verify`
```
agent-strace verify [session-id] [--format text|json]
agent-strace verify --from-export FILE [--format text|json]
agent-strace verify --note [REV] [--format text|json]
```
Verify a session hash chain, check an EU AI Act export package, or check a
review note against local sessions.

Each event after the first stores `prev_hash`, the SHA-256 of the exact
previous line of `events.ndjson`. `verify` reports one state and exits 0 only
for `unanchored`:

| State | Meaning | Exit |
|---|---|---|
| `unanchored` | Every event after the first links to the exact previous line. A single event is `unanchored` | 0 |
| `partial` | Some events after the first have no `prev_hash`. Every link that is present matches | 1 |
| `legacy` | Two or more events and no links. Sessions recorded before v0.62.0 look like this | 1 |
| `empty` | No events | 1 |
| `missing` | The session has no `events.ndjson` | 1 |
| `broken` | A link does not match, the first event has a `prev_hash`, a `prev_hash` is not a string, or a line is not a UTF-8 JSON object | 1 |

A missing link means an edit to the event before it can't be detected, so
`partial` and `legacy` fail. These are the states `validate` reports. See
[Hash-chain states](trace-schema.md#hash-chain-states). Only `verify` reports
`missing`.

`--format json` prints these keys:

| Key | Value |
|---|---|
| `session_id` | Full session ID |
| `ok` | `true` only for `unanchored`, the same as exit 0 |
| `total_events` | Number of non-blank lines in `events.ndjson` |
| `broken_at` | 0-based index of the line that breaks the chain, or `null` |
| `broken_event_id` | `event_id` of that line, or `""` when it has none or can't be parsed |
| `state` | One of the states above |
| `links_verified` | Links that are present and match, counted up to a broken line |
| `first_unlinked_at` | 0-based index of the first event after the first with no `prev_hash`, or `null` |
| `root_hash` | SHA-256 of the last line, or `""` with no events. The EU AI Act export uses the same value |

The chain is not keyed or anchored. It can't detect events deleted from the
end, or an edit followed by a rebuild of every later hash. To catch those, keep
`root_hash` and `total_events` from `verify --format json` somewhere the agent
can't write, and compare them later.

`--from-export FILE` checks an EU AI Act package. See
[EU AI Act export package](#eu-ai-act-export-package).

`--note [REV]` reads the [review note](review.md#review-notes) attached to
`REV` (default `HEAD`) and compares each session it names with the trace
directory. A session is `match`, `extended` (the note's events match and
more were added), `differs`, `missing`, or `unreadable`. It exits 0 only when
every session is `match` or `extended`, and 1 with no note, an unsupported
note, or a `REV` that is not a commit. It compares event logs only and does
not re-derive the findings. JSON has `ref`, `commit`, `ok`, `state`
(`checked`, `no_note`, or `unsupported`) and `reason`. When checked, it adds
`note_head`, `published_at`, `tool` and `sessions`, each with `session_id`,
`state`, `note_events`, `note_chain`, `events` and `chain`. It can't be
combined with a session ID or `--from-export`.

### `identity`
```
agent-strace identity show
agent-strace identity sign [session-id] [--agent-name NAME]
agent-strace identity verify [session-id]
```
Machine identity for agent sessions. `show` creates a persistent identity if one does not exist, and says where it created it. It is stored in `~/.agent-trace/identity.json`, or in the file that `AGENT_TRACE_IDENTITY_FILE` names, and it holds the secret HMAC key. It is written to a temporary file in the same folder, which then replaces it. On POSIX the file has mode `0600`, and `~/.agent-trace` is created with mode `0700`, or set to `0700` when others can use it. A folder that `AGENT_TRACE_IDENTITY_FILE` names is created with mode `0700` when it is missing, and otherwise left as it is. An existing identity file that gives group or others any access is set to `0600` the next time `show`, `sign` or `verify` reads it. A symlinked identity file stays a link, and its target is replaced. When the target is outside `~/.agent-trace`, its folder is left as it is. An identity file that cannot be read, is not valid JSON, or has no usable `key_hex` or `identity_id` is never replaced: `show`, `sign` and `verify` print one line that names it and exit 1, and the file is left unchanged, since a new key would stop earlier signatures from verifying. `sign` writes an HMAC-SHA256 signature to `identity.json` in the session directory, and creates the identity first if there is none. `verify` checks that signature with this machine's key, and exits 1 when the identity or the signature is missing or does not match. Both take the latest session when no ID is given.

| Flag | Description |
|---|---|
| `sign --agent-name NAME` | Name that `sign` records in the signature file. It is saved in the identity when `sign` creates the identity or the identity has no name yet. An identity that already has a name keeps it, and the flag is then ignored |

The signature covers only these `meta.json` fields: `session_id`, `agent_name`, `started_at`, `ended_at`, `tool_calls` and `errors`. It does not cover the events; use [`verify`](#verify) for those. The key never leaves the machine, so only a machine with the same identity file can check a signature. A signature shows that this identity signed the session. It is not proof for someone who does not hold the key.

### `workspace`
```
agent-strace workspace list
agent-strace workspace new <name>
agent-strace workspace use <name>
agent-strace workspace rm <name> [--force]
```
Isolated workspaces — each workspace has its own session store under `<trace-dir>/workspaces/<name>/`. `use` prints `export AGENT_STRACE_WORKSPACE=<name>`; run `eval $(agent-strace workspace use <name>)` so later commands in that shell read and write that workspace. `rm` refuses to delete a workspace that has sessions unless `--force` is given.

---

<a id="analysis-across-sessions"></a>

## Labs: Cost and reports

### `cost`
```
agent-strace cost [session-id] [--model MODEL] [--input-price N] [--output-price N]
agent-strace cost --breakdown provider [--since DATE_OR_DURATION] [--csv] [--live-pricing]
agent-strace cost --tenant ID [--since DATE_OR_DURATION]
```
Token and dollar cost by phase. Flags wasted spend on failed phases.

Tokens are estimated from the size of each event. A session that records each
model request as an `llm_response` with no `llm_request` and its own token
counts, as OpenAI Codex does, is priced from those recorded counts instead,
and no event is also estimated from size. So is a Claude Code session read by
[`import`](#import), whose `assistant_response` events carry each response's
recorded usage; a response recorded on several events with the same
`message_id` counts once. Sessions recorded by hooks carry no usage and keep
the size estimate. `tree`, `timeline`, `replay`, `watch` and the EU AI Act
compliance export count tokens the same way. See
[Responses recorded without a request](production.md#responses-recorded-without-a-request)
and
[Model responses imported from a transcript](production.md#model-responses-imported-from-a-transcript).

`--breakdown provider` aggregates all stored sessions in the selected window by
inferred provider and model. It uses actual recorded token counters and a bundled,
dated pricing snapshot, so the default path makes no network calls. CSV output has
the stable columns `provider`, `model`, `session_id`, `input_tokens`,
`output_tokens`, and `cost_usd`, followed by `cache_read_tokens` and
`cache_write_tokens`. Usage recorded without a model name is listed
under the model `(not recorded)` (an empty `model` in CSV) and the provider
`Unknown`, with no estimated price.

**Model names.** A recorded model name finds its bundled price by this rule.
Case is ignored. One provider prefix is dropped: `bedrock/`, `aws/bedrock/`,
`openai/`, `anthropic/`, `google/` or `models/`. A Bedrock ARN in the `aws`,
`aws-us-gov` or `aws-cn` partition stands for the model ID after its
`foundation-model/` or `inference-profile/`. Then a Bedrock geography prefix
is dropped (`us.`, `eu.`, `apac.`, `jp.`, `au.`, `us-gov.`, `ca.`, `in.` or
`global.`), and then a leading `anthropic.`. Then, in a name that starts with
`claude-`, a dot between two digits reads as a dash. The name uses the longest
table name that it equals, or that it starts with followed by `-`, `:` or `@`.
So `us.anthropic.claude-sonnet-4-5-20250929-v1:0`,
`anthropic.claude-sonnet-4-5-20250929-v1:0`, `claude-sonnet-4-5-20250929` and
`claude-sonnet-4.5` use `claude-sonnet-4-5`, `anthropic/claude-3.5-sonnet:beta`
uses `claude-3-5-sonnet`, and `gpt-4o-2024-08-06` uses `gpt-4o`. A name such as
`claude` or `claude-opus-47` has no price. [`compaction`](#compaction),
[`inflation`](#inflation), [`token-budget`](#token-budget) and
[`watch`](#watch) read model names by the same rule.

**AWS Bedrock.** These names are listed under AWS Bedrock: a `bedrock/` or
`aws/bedrock/` name, a model ID that starts with a Bedrock vendor, with or
without a geography prefix, and every Bedrock ARN. The Bedrock vendors are
`ai21.`, `amazon.`, `anthropic.`, `cohere.`, `deepseek.`, `luma.`, `meta.`,
`minimax.`, `mistral.`, `moonshot.`, `moonshotai.`, `nvidia.`, `openai.`,
`qwen.`, `stability.`, `twelvelabs.`, `writer.`, `xai.` and `zai.`. A Bedrock
model with no bundled price, such as `deepseek.v3.2`, is listed under AWS
Bedrock with no estimated price. An application inference profile,
provisioned model or custom model ARN names no model. It is listed under AWS
Bedrock with no estimated price.

A `us.`, `eu.`, `apac.`, `jp.`, `au.`, `us-gov.`, `ca.` or `in.` profile of
Claude Sonnet 4.5, Haiku 4.5, Opus 4.5 or a later model costs 1.1 times the
bundled rate, which is the global rate. All five rates are multiplied: input,
output, cache read, cache write and long cache write. This holds inside
`bedrock/`, `aws/bedrock/` and an inference-profile ARN too. The
[Anthropic pricing page](https://platform.claude.com/docs/en/about-claude/pricing)
says regional and multi-region endpoints cost 10 percent more than global
ones for these models. The
[AWS Bedrock pricing page](https://aws.amazon.com/bedrock/pricing/) lists the
US rates of Claude Sonnet 4.5 at 1.1 times its global rates. Older models get
no premium, as the Anthropic page leaves them out: `claude-opus-4-1`,
`claude-opus-4`, `claude-sonnet-4`, `claude-3-7-sonnet`, `claude-3-5-sonnet`,
`claude-3-haiku` and `claude-3-opus`. Non-Claude models such as Nova get none
either.

A `global.` profile, a bare `anthropic.` model ID and a foundation-model ARN
use the bundled rate. A `global.` profile has no premium. A bare ID or a
foundation-model ARN does not show whether the call went to a regional
endpoint.
[Claude in Amazon Bedrock](https://platform.claude.com/docs/en/build-with-claude/claude-in-amazon-bedrock)
always uses a bare ID, and its region is part of the endpoint. So on a
regional endpoint the real cost is 10 percent higher than the estimate.

| Flag | Default | Description |
|---|---|---|
| `--model` | `sonnet` | `sonnet`, `opus`, `haiku`, `gpt4`, `gpt4o` |
| `--input-price` | — | Custom input price per 1M tokens (requires `--output-price`) |
| `--output-price` | — | Custom output price per 1M tokens (requires `--input-price`) |
| `--breakdown provider` | — | Aggregate Anthropic, OpenAI, AWS Bedrock, and Gemini usage |
| `--since DATE_OR_DURATION` | `30d` | ISO date or time, or a duration of ASCII digits and `d`, `h` or `w`, such as `7d`, `24h`, or `2w`. A time with no zone, or ending in `Z`, is UTC. Any other value prints one `Error:` line on stderr and exits 1 |
| `--csv` | off | Emit raw per-session/model rows instead of the dashboard |
| `--live-pricing` | off | Request authoritative live rates; error when compatible provider APIs are unavailable rather than scrape or guess |
| `--tenant ID` | — | Scope an explicit session or aggregate the selected time window to one tenant |

Recorded prompt-cache usage is priced at the model's cache rates: cache reads
(cached input) at the cache read rate and cache writes at the cache write rate.
A write recorded with the long lifetime (Anthropic 1 hour, OpenAI 12 hours) uses
the long write rate. These usage shapes are read:

| Source | Cache fields | Input count |
|---|---|---|
| OpenAI Chat Completions | `prompt_tokens_details`: `cached_tokens`, `cache_write_tokens` | `prompt_tokens` includes them |
| OpenAI Responses | `input_tokens_details`: `cached_tokens`, `cache_write_tokens`, `cache_write_tokens_details` (`ttl_30m_tokens`, `ttl_12h_tokens`) | `input_tokens` includes them |
| OpenAI Codex `token_usage` | `cached_input_tokens`, `cache_write_input_tokens` | `input_tokens` includes them |
| Anthropic Messages, imported Claude Code transcripts | `cache_read_input_tokens`, `cache_creation_input_tokens`, `cache_creation` (`ephemeral_5m_input_tokens`, `ephemeral_1h_input_tokens`) | `input_tokens` excludes them, so they are added |
| Bedrock Converse | `cacheReadInputTokens`, `cacheWriteInputTokens`, `cacheDetails` (`ttl`, `inputTokens`) | `inputTokens` excludes them, so they are added |
| Gemini | `cachedContentTokenCount` | `promptTokenCount` includes them |

`input_tokens` in every report is the whole input, cache reads and writes
included, and the cache parts are reported beside it: in the per-session text
output when non-zero, and in the CSV columns above. Anthropic and Bedrock usage
therefore reports more input tokens than its own `input_tokens` field. Gemini
thinking tokens are counted as output and tool-use prompt tokens as input, as
Gemini bills them. OpenAI and Codex output already includes reasoning tokens.

A recorded count that is negative or above 9,007,199,254,740,991 (`2**53 - 1`)
reads as missing, as if the field were absent. So a session whose responses
record no usable count keeps the size estimate. Above `2**53 - 1`, a JSON
reader that uses doubles cannot keep every count exact (see
[I-JSON](https://www.rfc-editor.org/rfc/rfc7493#section-2.2)). Earlier
versions read a larger count, so a huge one could make a cost infinite or stop
the command with an `OverflowError`.

Cache tokens are billed at the input rate when the model has no published
cache rate (for example the `haiku`, `gpt4` and `gpt4o` choices of `--model`,
retired models, and `--input-price`), and a long write without its own rate
uses the default write rate. Tokens estimated from event size have no cache
split. Pricing estimates exclude batch discounts, service-tier differences,
long-context premiums, data-residency premiums, cache storage fees, and
non-token charges. The only regional difference they include is the Bedrock
premium above. Other regional rates, such as GovCloud rates, are excluded.
When a pricing page lists a temporary promotional price and the price that
follows it, the following price is used. To update the bundled table, check the
official URLs in `PRICING_SOURCES`, update `PRICING` (each key's provider is
derived from its name), advance `PRICING_SNAPSHOT_DATE`, and extend
`tests/test_provider_cost.py` for every added model family.

### `budget-report`
```
agent-strace budget-report [--since DATE] [--until DATE] [--format text|markdown|json]
```
Weekly spend digest: total cost, top sessions, cost by tool, watchdog savings.

| Flag | Description |
|---|---|
| `--since DATE` | Start of the window: an ISO date or time, or a duration such as `7d` or `24h`. Default: 7 days before `--until` |
| `--until DATE` | End of the window, in the same forms (default: now). |
| `--team TEAM` | Keep only sessions whose `team` metadata is exactly TEAM |
| `--format text\|markdown\|json` | Output format (default: `text`) |
| `--endpoint URL` | Accepted but not used: reading a remote collector is not implemented, so the report always reads the local store. Prints `budget-report: --endpoint is not used yet; reading the local store` on stderr and keeps the exit code |

`--since` and `--until` take a duration as `Nd`, `Nh`, `Nm` or `Ns`, such as `7d` or `24h`, or an ISO date or time. A date, or a time with no zone, is UTC, and the report shows its dates in UTC.

### `team-report`
```
agent-strace team-report [--since DATE] [--until DATE] [--by author|branch|pr] [--export text|csv|json] [--outlier-threshold N]
```
Team cost attribution across recorded sessions. By default it groups spend by git author, using the last author of modified files when git is available. If git is unavailable or a file has no history, it falls back to session attribution and the local user.

A session's modified files are those its write calls and `file_write` events name, as [`lint`'s `no-output`](#lint) counts writes, plus the files of any other call whose name contains `write` or `edit`, unless it is a text editor `view` or a dry run. Earlier versions read only a call's `file_path` or `path` argument, so they missed the `notebook_path` of `NotebookEdit`, and missed `apply_patch`, `patch`, `create`, `insert`, `str_replace`, `search_replace` and `delete_file` calls.

| Flag | Description |
|---|---|
| `--since DATE` | Start of reporting window. Accepts ISO dates or durations like `7d`; default is 7 days before `--until` |
| `--until DATE` | End of reporting window. Accepts ISO dates or durations like `7d`; default is now |
| `--by author\|branch\|pr` | Group by git author, active branch, or PR inferred from branch names like `pr-123` (default: `author`) |
| `--export text\|csv\|json` | Output format (default: `text`). `csv` is intended for spreadsheets and finance workflows |
| `--outlier-threshold N` | Flag sessions whose cost is above `N` times the report average; default is `2.0`. N must be a finite number above 0: `0`, a negative number, `nan` or `inf` prints one `Error:` line on stderr and exits 1. Earlier versions read `0` as `2.0` |

`--since` and `--until` take a duration as `Nd`, `Nh`, `Nm` or `Ns`, such as `7d` or `24h`, or an ISO date or time. A date, or a time with no zone, is UTC, and the report shows its dates in UTC.

With `--by author`, a session whose modified files have more than one last
author is split between them by their share of the files, so a row can count
part of a session, such as 2 of 3 files. In JSON, the `sessions`, `tool_calls`
and `unpriced_sessions` of each row and `total_sessions` and `total_tool_calls`
are integers, such as `1`, when whole, and keep the fraction, such as `0.5`,
when not. Costs stay floats. Earlier versions wrote every count but the
top-level `unpriced_sessions` as a float, such as `1.0`. CSV keeps three
decimals, such as `1.000`.

Session costs are `agent-strace cost` totals at the default model. A session
that command refuses, or whose events cannot be read, is not priced: it is left
out of the total, the averages and the outliers, and the Total line says how
many sessions were not priced. A group with no priced session shows `n/a` for
its cost and average (empty in CSV, `null` in JSON), and so does the total when
no session in the report is priced. CSV output has an
`unpriced_sessions` column and JSON an `unpriced_sessions` field.

### `dashboard`
```
agent-strace dashboard [--limit N] [--agent NAME] [-o FILE]
agent-strace dashboard --trend [--since Nd] [--html FILE]
agent-strace dashboard annotate --date YYYY-MM-DD --note TEXT
```
Multi-session aggregate view. `--trend` shows eval quality and behavioral metrics over time.

| Flag | Description |
|---|---|
| `--limit N` | Show the newest N sessions (default: `50`). N must be 1 or more: a lower value prints `invalid --limit value: use a number of sessions, 1 or more` on stderr, exits 1 and writes no `-o` file. Earlier versions read `0` as `50`. Not read with `--trend` |
| `--agent NAME` | Keep only sessions whose agent name contains NAME, ignoring case. Applied before `--limit`. Not read with `--trend` |
| `--output FILE`, `-o FILE` | Write the aggregate view to FILE as an HTML page instead of printing it. Not read with `--trend` |
| `--trend` | Show quality and behavioral metrics over time |
| `--since Nd` | With `--trend`, only sessions from the last N days (see below). Not read without `--trend` |
| `--html FILE` | With `--trend`, write a self-contained HTML trend report to FILE. Without `--trend` it is not read and no file is written |

The eval quality comes from the eval.json that [`eval run` and `eval ci`](#eval)
save in each session. `--trend` prints a `Quality trend (eval pass rate):` line
for each scorer, with its pass rate in the earlier and the later half of the
sessions, and `--trend --html` draws a chart for each. A session with no
eval.json has no eval scores, and with none in any session the section is left
out.

A session's errors include its [failed model requests](production.md#session-error-counts), and a session with any error is not
counted as succeeded. Neither is a session whose `session_end` says it timed
out or was killed (a timeout or killed status, a reason naming one, or a
nonzero exit code); earlier versions counted such a session as succeeded when
it recorded no errors. A session with no `session_end` and no errors still
counts as succeeded. For a session recorded by an earlier version, whose
stored count leaves failed requests out, the dashboard shows the larger of the
stored count and the count from its events. The `--trend` error rate counts
failed requests too.

Session costs, the total and the cost trend match `agent-strace cost` with its
default model, so recorded token usage, cache reads and writes included, is
priced at the model's rates. Earlier versions priced each session's token count
at a flat $3 per million. A session whose events cannot be read, or that
`agent-strace cost` refuses, is not priced: its cost shows `n/a`, it is left out
of the total and the cost trend, and the total says how many sessions were not
priced (`--trend` prints a `Sessions not priced` line, and its HTML report
marks the cost chart). It is never counted as $0.

Values from the trace are escaped in the HTML from `-o` and `--trend --html`,
so markup in them shows as text.

A `started_at` that is not a usable time shows as `?`, and `--trend --since`
leaves the session out. `--trend --html` takes its period and annotation
positions from the usable starts. With none, the period is empty and no
annotation is placed. See [`list`](#list).

`--trend --since` is the last N days, as `N` or `Nd`, such as `7`, `7d` or
`0.5d`. N is ASCII digits with at most one `.` between digits. `0d` selects
nothing. Any other value, an empty one too, prints
`invalid --since value: use a number of days as N or Nd, such as 7d` on stderr
and exits 1, and `--html` writes no file. Without `--trend`, `dashboard` does
not read `--since`.

```bash
# Add a timeline annotation (appears as a vertical marker on trend charts)
agent-strace dashboard annotate --date 2026-05-10 --note "Added retry policy"
```

### `oncall`
```
agent-strace oncall --rotation-start DATE [--scope GLOB] [--repo PATH] [--since-days N]
```
List the files that agents wrote in recent sessions, with the lines git shows changed in each, so you can read them before a rotation.

| Flag | Description |
|---|---|
| `--rotation-start DATE` | Required. The rotation start as `YYYY-MM-DD`, in UTC. It sets only the days count in the header. Any other value prints one `Error:` line on stderr and exits 1. Earlier versions counted it as today |
| `--scope GLOB` | Only files that match GLOB (default: `**`, every file). See below |
| `--repo PATH` | Git repository whose worktrees `--scope` matches against and whose history gives the changed lines (default: `.`) |
| `--since-days N` | Read sessions that started in the last N days (default: `30`). `0` reads none; earlier versions read it as `30` |

A session's writes are those its write calls and `file_write` events name, as
[`lint`'s `no-output`](#lint) and [`team-report`](#team-report) count them, so
`apply_patch`, `NotebookEdit`, `write_file`, `multiedit` and MCP write tools
count, and a dry run or a failed patch does not. Earlier versions counted only
calls named `write`, `edit`, `create`, `str_replace` or `file_write`, or with
no tool name, and read only their `file_path` or `path` argument.

Every file an agent wrote is listed, even one you have committed since. The
commit that lands an agent's change is usually made as you, by you or by the
agent, so a commit of yours does not show that you read the file.

A session whose events cannot be read lists no file, and stderr says how many
were skipped, as `Skipped 1 unreadable session(s).` They still count in
`Sessions scanned`.

`--scope` matches each path relative to the root of the worktree that holds it,
so `src/payments/**` also selects files that the agent recorded with absolute
paths, in any worktree of the repository. An absolute recorded path inside a
worktree can also match in full, preserving globs such as `**/*.py` and
`**/src/**`. Files outside the worktrees are left out unless `GLOB` is an
absolute path that matches them. Relative paths from a session outside every
worktree (for example, a separate container checkout) are not included.

### `curve`
```
agent-strace curve [--min-sessions N] [--export csv]
```
Deprecated: removed in 1.0.0, with no replacement. See [Deprecated commands](labs.md#deprecated-commands).

Personal agent cost-efficiency curve by task type. Verdict per type: efficient / over sweet spot / do this yourself.

A session whose `started_at` is not a usable time counts in the sessions, but
the days come from the usable starts only. See [`list`](#list).

### `inflation`
```
agent-strace inflation [--compare MODELS] [--sessions N] [--daily-sessions N]
```
Deprecated: removed in 1.0.0, with no replacement. See [Deprecated commands](labs.md#deprecated-commands).

Estimate how many more tokens, and how much more money, the stored sessions would cost on another model's tokenizer. No API calls required.

It reads the `llm_request`, `user_prompt`, `assistant_response` and `llm_response` events of the newest sessions. It estimates the tokens of the system prompt, tool definitions, user messages and assistant messages from their size. Each count is multiplied by each model's tokenizer factor and rounded.

| Flag | Default | Description |
|---|---|---|
| `--compare MODELS` | `claude-opus-4-6,claude-opus-4-7` | The baseline model and the model to compare, as two names separated by one comma. Space around each name is ignored. Each name must have a tokenizer factor. |
| `--sessions N` | `30` | Read the newest N sessions. Must be 1 or more. |
| `--daily-sessions N` | `8` | Sessions per day for the Daily and Monthly rows. Must be a finite number, 0 or more. A month is 30 days. |

Prices come from the bundled table that [`cost`](#cost) uses. The system prompt, tool definitions and user messages use the input rate. Assistant messages use the output rate. A Bedrock name is priced as in `cost --breakdown provider`, so a `us.`, `eu.`, `apac.`, `jp.`, `au.`, `us-gov.`, `ca.` or `in.` profile of Claude Sonnet 4.5, Haiku 4.5, Opus 4.5 or a later model costs 1.1 times the bundled rate. A model with no bundled price, such as `gpt-4`, `o1` or `gemini-1.5-pro`, shows `n/a` in each cost cell of its column and in each cost delta. Its token rows still print. `claude-sonnet-4-7` uses the `claude-sonnet-4` price, as in `cost` and `dashboard`.

These models have a tokenizer factor. `claude-opus-4-6` is the 1.0 baseline.

| Factor | Models |
|---|---|
| 0.95 | `gemini-1.5-pro`, `gemini-2.0-flash` |
| 1.00 | `claude-opus-4-6`, `claude-sonnet-4-5`, `claude-haiku-3-5`, `claude-3-opus`, `claude-3-sonnet`, `claude-3-haiku`, `gpt-4` |
| 1.05 | `gpt-4o`, `gpt-4o-mini`, `o1`, `o3` |
| 1.35 | `claude-sonnet-4-7` |
| 1.38 | `claude-opus-4-7` |

A model name resolves by the **Model names** rule of [`cost`](#cost). Case is ignored. A provider prefix such as `anthropic/` or `bedrock/`, a Bedrock geography prefix such as `us.`, `jp.`, `au.`, `us-gov.` or `global.`, and then a leading `anthropic.` are dropped. A Bedrock foundation-model or inference-profile ARN stands for its model ID. In a name that starts with `claude-`, a dot between two digits reads as a dash. A dated or suffixed name resolves to its base model: the longest name in the table that it equals, or that it starts with followed by `-`, `:` or `@`. So `gpt-4o-2024-08-06` uses `gpt-4o`, `gpt-4o-mini-2024-07-18` uses `gpt-4o-mini`, and `anthropic/claude-opus-4-7`, `anthropic.claude-opus-4-7`, `us.anthropic.claude-opus-4-7-v1:0` and `claude-opus-4.7` use `claude-opus-4-7`. A name such as `claude` or `claude-opus-47` has no factor.

The header counts only the sessions with prompt or model content. A session with only tool calls is left out, so it does not lower the per-session average. With no such session, the count and the averages are 0. "Largest inflation source" names the content type that adds the most tokens. A tie keeps the first type in table order. The line is left out when no type adds tokens.

`inflation` refuses the values below before it reads any session. It prints one `Error:` line to stderr that names the flag and the value, prints nothing to stdout, and exits 2.

- A `--compare` value that is not two names separated by one comma, or that has an empty name.
- A `--compare` model with no tokenizer factor. The message lists the models that have one.
- A `--sessions` value below 1.
- A `--daily-sessions` value that is negative, `nan` or infinite. A value too large for a float, such as `1e400`, is infinite.

---

## Labs: Collector, administration and compliance

### `server`
```
agent-strace server [--port N] [--host HOST] [--storage DIR] [--auth-key KEY]
                     [--allow-host NAME] [--max-body-bytes N] [--dashboard]
agent-strace server keygen
```
Start a server-side event collector. See [server.md](server.md) and the [collector wire contract](collector-contract.md).

| Flag | Description |
|---|---|
| `--port N` | Port to listen on (default: 4317) |
| `--host HOST` | Host to bind to (default: `127.0.0.1` with `--dashboard`, otherwise `0.0.0.0`) |
| `--storage DIR` | Trace storage directory (default: `$AGENT_STRACE_STORAGE` or `.agent-traces`) |
| `--dashboard` | Serve the session list and evidence review at `/`; non-loopback binding requires a key from `AGENT_STRACE_AUTH_KEY` or `--auth-key` |
| `--auth-key KEY` | Require `Authorization: Bearer KEY` on all requests. Prefer setting `AGENT_STRACE_AUTH_KEY`: a key on the command line shows in the process list and shell history. The flag wins over the variable |
| `--allow-host NAME` | Also accept GET requests whose `Host` is `NAME`, on any port. Repeatable. For a tunnel, forwarded port or reverse proxy that passes its own name. Exact match, no wildcards. No effect with `--auth-key` or on a non-loopback bind |
| `--max-body-bytes N` | Largest POST body the server reads, in bytes: a whole number above 0 (default: `$AGENT_STRACE_MAX_BODY_BYTES`, else 16777216, which is 16 MiB). A larger `Content-Length` gets 413 before any of the body is read |

A POST without `Content-Length`, or with `Transfer-Encoding` such as `chunked`, gets 411, and a `Content-Length` that is not decimal digits gets 400. The server closes the connection after each of these replies ([server.md](server.md#request-body-limit)).

The server stores each `POST /events` line with a given session and `seq` once, so a client can resend a batch, and `GET /sessions/<id>` returns `event_count` and `max_seq`. It keeps the `seq` values in memory and stores nothing for a session besides `meta.json` and `events.ndjson` ([server.md](server.md#resent-batches-and-counts)).

`POST /evidence` stores a [standalone check report](collector-contract.md#standalone-check-reports), as `push --evidence-only` sends it, in its own `.<case code>.json` file in the storage directory, apart from the sessions, and `GET /evidence/<case code>` reads it back. A body over 4096 bytes gets 413, a report that breaks the contract 400, and a case code that a session or a different report already has 409 ([server.md](server.md#api-reference)).

To refuse requests from web pages, the server answers 403 to any POST with an `Origin` header and, on a loopback bind without `--auth-key`, to any GET whose `Host` is not `localhost`, an IP address or an `--allow-host` name ([server.md](server.md#local-evidence-review)).

The server has no SSO, so it refuses to start with `--auth`, `--oidc-issuer`, `--oidc-client-id`, `--oidc-client-secret` or `--enforce-sso`; set `AGENT_STRACE_AUTH_KEY` (or `--auth-key`) to require authentication.

`keygen` prints a new `ast_`-prefixed API key to stdout. Give it to the server in `AGENT_STRACE_AUTH_KEY`. On an agent machine, the same variable adds `Authorization: Bearer <key>` to the events and session metadata that the hooks send to `AGENT_STRACE_ENDPOINT`, and [`org-report --endpoint`](#org-report) reads it when `--auth-key-file` is not given. [`login`](#login) and [`push`](#push) use the key saved in `~/.agent-strace/push.json` instead, [`apply`](#apply) takes `--auth-key`, and `watch --stream-to` sends no `Authorization` header.

### `auth`
```
agent-strace auth login --server URL [--force]
agent-strace auth logout --server URL
agent-strace auth status [--server URL]
```
Deprecated: removed in 1.0.0. Use [`agent-strace login`](#login) for `auth login`, [`agent-strace logout`](#logout) for `auth logout`, and [`agent-strace login --status`](#login) for `auth status`. See [Deprecated commands](labs.md#deprecated-commands).

An existing `~/.agent-strace/auth.json` is left in place. Nothing but these deprecated commands reads it: `login` and `logout` do not, and do not move its tokens to `push.json`. It is safe to delete.

Authenticate with a hosted collector that has SSO enabled. `login` asks you to open `<URL>/auth/login`, complete the IdP login, and paste the token from the success page. `agent-strace server` has no SSO and serves no `/auth/login`. The token is stored per server in `~/.agent-strace/auth.json` (mode `0600`, written atomically under a file lock, in a `~/.agent-strace` directory that `auth login` and `auth logout` create with mode `0700`, or set to `0700` when others can use it) and expires after one hour. `--force` re-authenticates when a valid token already exists. `status` without `--server` lists every stored server. Other commands do not read the stored token; `apply --server` authenticates with `--auth-key`.

### `rbac`
```
agent-strace rbac assign (--user EMAIL | --group GROUP) --role ROLE [--workspace ID] [--by NAME]
agent-strace rbac revoke (--user EMAIL | --group GROUP) [--workspace ID]
agent-strace rbac list [--workspace ID]
agent-strace rbac check --user EMAIL --action ACTION [--workspace ID]
```
Manage org-level and workspace-scoped role assignments. Org roles are `owner`,
`admin`, `member`, `viewer`, and `machine`. Workspace roles are
`workspace:admin`, `workspace:member`, and `workspace:viewer`.

| Flag | Description |
|---|---|
| `--user EMAIL` | Select a user principal for `assign` or `revoke`; required unless `--group` is used |
| `--group GROUP` | Select a group principal for `assign` or `revoke`; required unless `--user` is used. With `--user` too, `assign` and `revoke` print `error: use --user or --group, not both` on stderr, change nothing and exit 2 |
| `--role ROLE` | Role to assign; required for `assign` |
| `--workspace ID` | Assign, revoke, list, or check in a workspace context; omit for org-level operations |
| `--by NAME` | Record the assigner name in the audit trail |
| `--action ACTION` | Authorization action to check; required for `check` |

Supported actions are `read_sessions`, `run_agent`, `annotate`,
`manage_policies`, `manage_identities`, `manage_workspaces`,
`export_compliance`, `manage_rbac`, `manage_billing`, and `manage_sso`.
Unknown actions require the effective `owner` role. `check` prints one line
that ends `: allowed` and exits 0, or ends `: denied` and exits 1, so a script
can test the exit code.

Assignments are stored in `rbac.json` in the global trace store (`--trace-dir`, else `$AGENT_TRACE_DIR`, else `.agent-traces`).

Earlier versions took `assign --user EMAIL --group GROUP`, stored EMAIL as a
`group` principal and dropped GROUP. Such an entry stays in `rbac.json` as it
is: `check` still matches it by EMAIL, and `list` shows its type as `group`.
Run `rbac assign --user EMAIL` again with its role, and its `--workspace` if it
has one, to store it as a `user`.

### `apply`
```
agent-strace apply [--config FILE] [--server URL] [--auth-key KEY] [--dry-run] [--dir DIR]
```
Apply `.agent-strace.yaml` to the local store, or to a hosted collector with `--server URL` (authenticated with `--auth-key KEY`). A `--auth-key` with a character that is not printable ASCII, such as a newline, is refused before any request, also with `--dry-run`: `apply` prints `--auth-key holds a character that is not printable ASCII, such as a newline` on stderr and exits 1. The POSTs to `--server` do not follow redirects, so pass the final URL. The GET that lists the server's workspaces follows a redirect only to the same scheme, host and port. `apply` makes that GET only when the config declares a workspace with a name. If it fails, or its reply is not a list of workspaces with names, `apply` prints one `!` line, sends nothing else and exits 1, also with `--dry-run`. In the config, `workspaces`, `identities`, `team_budgets` and `rbac` each hold a list of `- key: value` items. The dashes of a list share one column, which may be indented or level with the section key, and the other keys of an item start in the column of its first key. Any other line in these sections, such as a nested map or list, a key in another column or a tab indent, is refused, and so is a section key in quotes, with an anchor or a tag, or with a value on its line, such as `rbac: []`: `apply` and `config-diff` print its line number on stderr, change nothing and exit 1. They also refuse, in these sections, a `<<` key and a value that starts with `&`, `*` or `!` (an anchor, alias or tag); to start a value with one of these three, quote it. A value that opens with a quote must end with the matching one on the same line, in these sections and after any other top-level key, such as `version: "1"`, and a top-level key that opens with a quote must close it on the same line, before its `:`; if not, the config is refused. A config that is not UTF-8 is refused too. So is a config that holds, anywhere, a character other than CR and LF that Python's `str.splitlines()` ends a line at (U+000B, U+000C, U+001C to U+001E, NEL, U+2028 or U+2029), since lines end only at CRLF, CR or LF as in YAML: the error names the line and the character, such as `line 3: remove the U+000C character; YAML does not allow it`. The lines inside other sections are skipped. A `#` starts a comment only at the start of a line or after a space; to keep such a `#`, quote the whole value. Escaped quotes are not supported, and a quoted value or top-level key with a ` #` inside its quotes after an escaped one, such as `'it''s #1'`, is refused. A comment after the closing quote is fine. Use `--dry-run` to preview changes without writing. The local store is `--dir DIR` when given, else the global trace store (`--trace-dir`, else `$AGENT_TRACE_DIR`, else `.agent-traces`).

### `config-diff`
```
agent-strace config-diff [--config FILE] [--dir DIR]
```
Show drift between `.agent-strace.yaml`, or the `--config FILE`, and the local store: `--dir DIR` when given, else the global trace store. It does not contact a hosted collector. It exits 0 whether or not it finds drift, and 1 when the config file is missing or refused.

### `tenant`
```
agent-strace tenant report [--month YYYY-MM] [--model sonnet|opus|haiku|gpt4|gpt4o] [--format text|json]
agent-strace tenant export ID [--format json] [--output FILE]
agent-strace tenant delete ID --confirm
```
Report monthly cost allocation (priced at `--model`, default `sonnet`), produce a tenant-scoped subject access export,
or irreversibly erase all local trace data for one tenant. Deletion requires
`--confirm` and appends a minimal audit record. See the
[multi-tenant deployment guide](tenancy.md) for isolation and GDPR notes.

`tenant report`, `tenant export`, `tenant delete` and `org-report` stop with
"corrupt session in tenant store: <id>" when that session's `started_at` is
not a usable Unix time. That covers text, NaN, a negative number, and a value
out of range, such as a time sent in milliseconds. `tenant delete` then
deletes nothing. The collector answers 400 to such a `started_at`, but a store
written by an older collector, or edited by hand, can still hold one. To
continue, set `started_at` in that session's `meta.json` to a Unix time in
seconds.

`tenant report`, `tenant export` and `tenant delete` also stop with this error
when a session's `meta.json` has no `tenant_id` but its events carry one.
`tenant delete` then deletes nothing. `org-report` and `cognitive-debt` do not
apply this check, so they are not affected. Normal capture never writes this
state, but an older store or a hand edit can. To continue, set `tenant_id` in
that session's `meta.json` to the tenant ID its events carry.

`tenant report`, `tenant export`, `tenant delete` and `org-report` also stop
with this error when a session's `meta.json` is corrupt: not valid JSON, not a
JSON object, or nested more than 128 levels. `tenant delete` then deletes
nothing. See [`list`](#list) for the fix.

### `retention`
```
agent-strace retention status [--retention-days N]
agent-strace retention hold add SESSION [SESSION ...] --reason TEXT
agent-strace retention hold add --since YYYY-MM-DD --until YYYY-MM-DD --reason TEXT
agent-strace retention hold list
agent-strace retention hold release HOLD_ID --reason TEXT
agent-strace retention clean [--dry-run] [--max-age-days N] [--max-sessions N] [--max-size-mb N] [--config FILE]
```
Enforce data retention policies. Configure via `.agent-strace.yaml`, or `.agent-strace.yml` when there is no `.agent-strace.yaml`:
```yaml
retention:
  min_age_days: 14
  max_age_days: 30
  max_sessions: 1000
  max_size_mb: 500
  on_delete: log
```
Limits apply in order: age, then session count, then storage size. The size
limit accounts for space freed by sessions already selected by the age/count
limits, including their compaction checkpoints, before selecting additional
sessions from oldest to newest. Use `retention clean --dry-run` to preview.

`on_delete: log`, the default, appends one JSON line with `deleted_at` and
`session_id` for each deleted session to `retention.log` in the store, or to
the file that `log_path` names. Any other value, such as `silent`, logs
nothing. A `#` at the start of a line or after a space starts a comment,
except inside quotes. `retention clean --config FILE` reads FILE instead of
the project policy, and the `clean` flags override both. A `--config` file
that is missing, cannot be read or is not UTF-8 stops `clean`, with or
without `--dry-run`, before it deletes anything, with one line such as
`[retention] cannot read --config file policy.yaml: No such file or directory`.
A policy that
cannot be used prints one `[retention]` line on stderr and exits 2.
`max_sessions` must be a nonnegative integer, and `max_size_mb` and
`max_age_days` finite numbers, with `max_size_mb` nonnegative, in a policy file
or as a flag. Any other value, such as `max_sessions: abc`,
`max_sessions: 10.0`, `max_size_mb: inf` or `--max-sessions -1`, stops `status`
and `clean`, with or without `--dry-run`, before anything is deleted, with a
line such as `[retention] max_sessions must be a nonnegative integer`. Before,
a value that was not a number stopped them with a traceback, and a negative
limit selected every closed session.
`--config` is a `clean` flag only: `retention status`, `health` and
`audit-readiness` read the project policy, and `retention hold` reads none.

The optional `min_age_days` floor (a nonnegative integer, default 0) protects
younger sessions even if a count or size limit cannot be met. An alternate
`--config` cannot lower the project floor. A `max_age_days` setting or flag
below the floor stops cleanup with an error, and so does a policy file that
holds U+000B, U+000C, U+001C to U+001E, NEL, U+2028 or U+2029 anywhere: lines
end only at CRLF, CR or LF, as in YAML. The project policy comes from
the current directory. Run scheduled cleanup from that directory or explicitly
pass its policy with `--config`. Choosing a store with `--trace-dir` alone
does not load a policy next to that store.

To keep evidence for an investigation, first add a hold. For example:

```sh
agent-strace retention hold add --since 2026-06-01 --until 2026-06-03 --reason "case 42"
agent-strace retention hold list
agent-strace retention clean --dry-run
agent-strace retention hold release HOLD_ID --reason "case 42 closed"
```

Use the ID printed by `add` or `list` for `HOLD_ID`. `hold add SESSION` needs
each whole stored session ID: a prefix prints `[retention] unknown session ID`
and exits 2. A range selects existing
sessions by start date, inclusive on both ends in UTC. Later imports need their
own hold. Overlapping holds must all be released before cleanup can delete a
session. Held sessions consume neither count nor size budget. Preview and cleanup
report held sessions separately from those protected by the floor.

Adds and releases append the ID, timestamp and reason to `retention-holds.ndjson`
in the store. Adds include the selected session IDs. Keep sensitive details out
of reasons. An empty or malformed history blocks cleanup and hold operations.
If a write was interrupted, pause cleanup, preserve the damaged file and
restore a verified complete history before resuming. Removing the file
removes all holds. These controls apply only to
`retention clean`. They cannot prevent manual deletion or tenant erasure.

`retention status` and `audit-readiness` show the floor and number of active
holds. Status compares the floor only when you pass `--retention-days`.
The audit defaults to 90 days. Its JSON keeps observed
coverage separate from `min_age_days`, `active_holds` and `floor_meets_requirement`
under `checks.retention_coverage`. The comparison does not change the score.
With a floor configured, `retention status` and `health` for Claude sessions
warn if the setting `cleanupPeriodDays` (default 30) is shorter. This
advisory check reads the user settings, then system `managed-settings.json`
and the visible JSON files in `managed-settings.d` in name order. The last
configured value takes precedence. It never reads transcript files.

Retention never deletes an open session, and open sessions do not count toward
`max_sessions` or `max_size_mb`. A session is open when its metadata has no end
time, or when a hook `.active-session*` marker in the trace store names it. An
end time that is not a usable Unix time, such as text, NaN, a negative number or
a value out of range, counts as no end time. An open session with no writes to
its directory for 7 days is treated as abandoned (for example, the agent crashed
before its session end hook ran) and is handled like a finished session.
`status` and `clean` print how many open sessions were kept.

Retention ages a session by its start time. When the start time is not a usable
Unix time, it uses the newest write to the session directory instead. That is
the latest time the session can have started. This applies to the age limit, the
order of the count and size limits, and the `Oldest:` line of `status`. A
session with no usable start time and no readable file time is kept and does
not count toward any limit.

`max_size_mb` measures only what retention can free: each finished session
directory plus its compaction checkpoint. Datasets, approval records, logs and
other files in the store are not counted. `status` reports the same measure for
all sessions as `Size`.

`clean` deletes under the store write lock and checks again that each session is
still finished, so a session resumed after selection is kept. Deleting a session
also removes its compaction checkpoint, its approval records, its entries in
`datasets/*.jsonl`, and any hook marker or pending-call state that names it.

### `org-report`
```
agent-strace org-report [--month YYYY-MM] [--team SELECTOR]
                         [--format text|json|html] [--anonymize]
                         [--model MODEL] [-o FILE]
                         [--endpoint URL] [--auth-key-file FILE]
                         [--ca-file FILE] [--allow-insecure-http]
```
Build a monthly organization digest from the flat trace directory plus all
workspace stores, or from one explicitly selected authenticated collector.
Spend is an offline estimate for sessions with usable event data and matches
`agent-strace cost` for the selected model; the report shows its coverage and
labels averages as per cost-estimated session. With no cost-estimated session,
the averages and median are `n/a` (`null` in JSON). Task
types and anomaly callouts are heuristics, not completion or efficiency
measurements. See the [organization reporting guide](org-report.md) for the
security boundary and interpretation details.

| Flag | Description |
|---|---|
| `--month YYYY-MM` | Half-open UTC calendar month; default is the current UTC month |
| `--team SELECTOR` | Exact team tag or workspace. Use `tag:NAME` or `workspace:NAME` to resolve a name collision |
| `--format text\|json\|html` | Terminal text, strict versioned JSON, or self-contained static HTML |
| `--anonymize` | Replace team/workspace and attributed identity labels with deterministic aliases local to this report |
| `--model MODEL` | Model whose bundled price is used for the offline estimate; default is `sonnet`. Any name in the bundled table that [`cost`](#cost) uses is accepted, such as `opus`, `claude-sonnet-4-5` or `gpt-5`, but only as written in the table: a dated or prefixed name is refused |
| `--output FILE`, `-o FILE` | Atomically write the complete report; symlinked destinations are refused |
| `--endpoint URL` | Explicit collector base URL. This command never infers it from `AGENT_STRACE_ENDPOINT`. The URL must be ASCII, with an international host name in its `xn--` form |
| `--auth-key-file FILE` | Read the collector bearer key from a file; otherwise use `AGENT_STRACE_AUTH_KEY` |
| `--ca-file FILE` | Trust a custom CA bundle for the HTTPS collector. Replaces the system CA store |
| `--allow-insecure-http` | Opt in to plain HTTP for a non-loopback collector |

### `compliance`
```
agent-strace compliance export [session-id] [--framework eu-ai-act|soc2|hipaa|all]
                                [--since Nd] [--output FILE]
```
Export a compliance report for the specified framework (default: `all`). Covers session retention, data handling, access logs, and policy enforcement evidence.

Without a session ID, `compliance export` reports each ended session that
started in the last `--since` days (default `30d`). It refuses when the store
refuses to read any session in it, even one outside that window, so it never
leaves out a session or reports it as empty. With a session ID, it refuses that
session the same way. A session whose `events.ndjson` is a symlink is refused
too. See
[Sessions with mismatched or unreadable events](#sessions-with-mismatched-or-unreadable-events).

`compliance export` also refuses to report a session whose `started_at`, or
`ended_at` when set, is not a Unix time in seconds. It prints one `Error:` line
on stderr and exits 1. It prints no report and writes no file. With a session
ID, the line is `Error: session started_at must be a Unix time in seconds`, or
the same message for `ended_at`. Without a session ID, or with `--since`, the
line names the session, as in
`Error: session <session-id> ended_at must be a Unix time in seconds`.
That path refuses a bad `started_at` first, when it lists the store, even for a
session outside the window. That line is
`Error: cannot read session <session-id>: started_at is not a usable time`.

`--since` is the last N days, as `N` or `Nd`, such as `7`, `7d` or `0.5d`. N is
ASCII digits with at most one `.` between digits. `0d` selects nothing. Any
other value, an empty one too, prints
`invalid --since value: use a number of days as N or Nd, such as 7d` on stderr
and exits 1, with or without a session ID. That check runs before the store is
read, so it prints no report and writes no `--output` file.

This is the legacy compatibility command. For a privacy-minimized, explicitly
heuristic evidence crosswalk with current versioned framework manifests, use
[`compliance-report`](#compliance-report). The two output schemas and claims
are intentionally separate.

| Framework | Coverage |
|---|---|
| `eu-ai-act` | Transparency, human oversight, data governance |
| `soc2` | Access control, availability, confidentiality |
| `hipaa` | PHI handling, audit trail, access logs |

For an auditor-facing EU AI Act Article 12/13 package, use the session export path:

```
agent-strace export <session-id> --format eu-ai-act --output compliance-report.json
agent-strace export --all --since 2026-01-01 --until 2026-03-31 \
  --format eu-ai-act --output Q1-audit.json
agent-strace verify --from-export compliance-report.json
agent-strace audit-readiness [--format text|json]
```

#### EU AI Act export package

Each session's `article_12.trace_integrity` holds:

| Key | Value |
|---|---|
| `hash_chain_valid` | `true` only when the session's chain is `unanchored` |
| `hash_chain_state` | The session's [`verify`](#verify) state |
| `root_hash` | SHA-256 of the last event line |
| `event_count` | Number of events |

`compliance_metadata.tamper_evident` is `true` only when the package has at
least one session and every session's `hash_chain_valid` is `true`. Sessions
that fail are still exported.

`verify --from-export FILE` exits 0 only when all of these hold:

- Every session has events, and each event's `seq` is its position, counting from 1.
- The first event has no `prev_hash`. Every later `prev_hash` and every
  `line_hash` is 64 lowercase hex characters. Each `prev_hash` equals the
  previous event's `line_hash`.
- `hash_chain_valid` is `true`. `hash_chain_state` is `unanchored`, or absent
  as in exports from earlier versions.
- `root_hash` equals the last event's `line_hash`, and `event_count` equals the
  number of events.
- `compliance_metadata.session_count` equals the number of sessions, and
  `tamper_evident` is `true`.
- `article_12.logging_obligations` holds the same records as the sessions.

A package with a session that has missing links or no events fails. A fully
linked session exported by an earlier version still passes. With
`--format json`, each entry in `failures` has `session_id`, `seq` (the
event's position), `event_id` and `reason`. `session_id` is `null` for a
problem with the whole package.

The check reads only the package. It can't compare summaries or Article 13
with the source store. It can't see a deleted event when the editor also fixed
`seq`, the links, `event_count` and `root_hash`. To catch that, compare each
session's `root_hash` and `event_count` with `root_hash` and `total_events`
from `agent-strace verify <session-id> --format json` on the source store.

### `compliance-report`

```
agent-strace compliance-report --framework aicpa-tsc|owasp-agentic|eu-ai-act
    [--since UTC_OR_DURATION] [--until UTC]
    [--format json|sarif|pdf] [--output FILE]
    [--policy FILE] [--rescan [installed|FILE]]
```

Build a privacy-minimized evidence crosswalk from the flat trace store and all
workspace stores. It reports only `evidence_observed`, `risk_signal`, `gap`, or
`not_assessed`. These are evidence labels, not control conclusions. JSON is the
authoritative output; SARIF and PDF are deterministic limited projections.
See the [compliance evidence guide](compliance-report.md) for interpretation,
framework sources, privacy behavior, and limitations.

| Flag | Description |
|---|---|
| `--framework ID` | Required crosswalk: `aicpa-tsc`, `owasp-agentic`, or `eu-ai-act` |
| `--since VALUE` | Inclusive UTC timestamp/date or duration such as `90d`; default is `90d` |
| `--until UTC` | Exclusive UTC timestamp/date; default is the fixed snapshot time |
| `--format FORMAT` | `json` (authoritative), `sarif`, or `pdf`; default is `json` |
| `--output FILE`, `-o FILE` | Atomically write a nonsymlinked private file with mode `0600`; required for PDF. A symlink in a parent directory must be [root-owned](#symlinked-parent-directories) |
| `--policy FILE` | Evaluate a bounded local policy at report time; outcomes are `would_allow`/`would_deny`, never historical authorization. Paths match as in [`audit`](#audit), with `.` and `..` resolved. A file that is missing, can't be read or is not a valid JSON object exits 2 |
| `--rescan [installed\|FILE]` | With no value or `installed`, explicitly reuse the installed manifest; a file selects a local versioned JSON manifest. Performs no network, CVE, or SBOM scan |

PDF support is optional: `pip install 'agent-strace[pdf]'`.

### `audit-readiness`
```
agent-strace audit-readiness [--retention-days N] [--format text|json]
```
Check whether the local trace store has hash-chain integrity, retention
coverage, timestamp continuity, and hash-chain presence before generating an
EU AI Act audit package.

Hash chain integrity fails when a session's chain is `broken` or its
`events.ndjson` is missing. Hash chain presence warns when a session's chain is
`empty`, `legacy` or `partial`, and lists it in `sessions_missing_prev_hashes`.
See the states under [`verify`](#verify). Missing links cost 20 points.

Hash chain integrity also fails when the store refuses to read a session: its
`meta.json` is [corrupt](#list), its `started_at`, or `ended_at` when set, is
not a usable time, a tenant ID in it is not valid, or its events are
[mismatched or unreadable](#sessions-with-mismatched-or-unreadable-events).
It fails too for each store entry that makes `export --all` refuse: a symlink,
a directory with no `meta.json` or no `events.ndjson`, a directory whose name
is not a session ID, and a session whose `meta.json` or `events.ndjson` is a
symlink or not a regular file. It fails as well for a session with an event
whose `data` is not an object or whose `timestamp` is not a Unix time in
seconds, because `export --all` refuses that session too. See
[non-object event data](#sessions-with-non-object-event-data) and
[unusable event timestamps](#sessions-with-unusable-event-timestamps). The
check counts the session or entry and names it with the reason:

```
FAIL Hash chain integrity: 4 sessions checked
  cannot read session c3d4e5f6a7b80003: line 5 of events.ndjson is not valid JSON
  cannot read session c3d4e5f6a7b80004: no meta.json
  cannot read session c3d4e5f6a7b80005: event data must be an object: event 3 of 7 (tool_call) has array data
```

With `--format json`, the session or entry is in `broken_sessions`, and in
`refused_sessions` with its `session_id` and `reason`. For an entry,
`session_id` holds its name.

Like `export --all`, the check skips plain files, and the `.approvals`,
`.tenant-journal`, `checkpoints` and `datasets` directories when they hold no
session files. Outside a workspace, it skips the `workspaces` directory the
same way. It reads a symlinked trace directory, but `export --all` refuses
one, so pass the real directory with `--trace-dir`.

`ready` needs a score of 80 or more, no broken chain and no missing links. A
session with missing links makes the store not `ready` even when retention and
continuity pass, because an EU AI Act export of that session fails
`verify --from-export`. The command exits 0 when the store is `ready` and 1
when it is not.

---

## Symlinked parent directories

`share --assignment`, `score`, `compliance-report --output`, and `validate`
refuse a path when one of its directories is a symbolic link, because a cloned
repository or an unpacked archive can plant links that move where these
commands read or write. They follow a symlink in a parent directory only when
all of these hold:

- root owns the symlink;
- root owns the directory that holds it;
- group and other users cannot write that directory, or it has the sticky bit.

This covers operating system links such as `/tmp`, `/var`, and `/etc` on macOS,
so absolute paths under the default macOS `TMPDIR` work. The components of a
trusted symlink's target are checked by the same rule. A symlink that the
current user owns is always refused. No symlink is trusted on Windows, where
Python reports owner ID 0 for every file, or when the command runs as root.

For `validate`, the rule covers the path to the session directory, whether
`TARGET` names the directory or the session is found by ID, prefix, or as the
latest session under `--trace-dir` or `AGENT_TRACE_DIR`. It also covers the
directories that hold the `--replay-baseline` file. On Windows, `validate`
also refuses directory junctions on these paths. When this rule refuses a
path, `validate` reports the session as `invalid` and exits 1.

`validate --corpus` resolves the path to the installed package first, so this
rule does not apply to that path. Python already imported agent-strace through
that path, so a symlink on it has already decided which code runs.

On Windows, `share --assignment` and `score` also refuse directory junctions in
the trace store, session, output, submission, comparison directory, and rubric
paths.

On Windows, `compliance-report` also refuses directory junctions in the output
path, the trace store directory, its session directories, and `.approvals`.

These are still refused when they are symbolic links, even root-owned ones:
the output file, the rubric, the submission bundle, the replay baseline file,
and the trace store directory that `share --assignment` reads.

Automatic uploads at the end of a session, and the search for earlier
recordings that [`push`](#push) offers, apply the same rule without a message:
they skip a trace store or project directory with an untrusted symlink on its
path.

---

## Sessions with non-object event data

Hook capture records every event's `data` as a JSON object, and
`agent-strace server` refuses an event whose `data` is not an object (see
[server.md](server.md#api-reference)). An older collector stored array, string,
number, and boolean `data` as it arrived, and a hand edit can store any JSON
value, so a session can still contain non-object data. A command that reads
keys from `data` checks the session first. If an event it reads has non-object
data, the command writes one line to stderr and exits 1 before it prints,
writes, sends, or opens anything. `optimize` with an LLM configured is the one
exception, described below. The line looks like this:

```
Error: session event data must be an object: event 6 of 25 (tool_call) has string data; 5 more events have non-object data
```

The message names the first such event by position and event type, gives the
JSON type of its data, and counts every other event in the session with
non-object data. It never includes data values or event IDs. Commands that read
more than one session name the session, for example `Error: session
c3d4e5f6a7b80003 event data must be an object: event 3 of 7 (tool_call) has
array data`.

These commands refuse such sessions: `a2a-tree`, `audit`, `budget-report`,
`cognitive-debt`, `compaction`, `compare`, `compliance export`,
`context-score --file`, `cost`, `dashboard --trend`, `diff`, `explain`,
`export` with `--format otlp`, `otlp-genai`, `temporal`, `eu-ai-act`, `ocsf`, or `atif`
or with `--backend`, `inflation`, `lint`, `mcp-scan --session`, `oncall`, `optimize`,
`policy generate`, `postmortem`, `pr-comment`, `replay`, `sample`, `share`,
`standup`, `stats`, `team-report`, `tenant report`, `timeline`, `token-budget`,
and `why`. A command refuses only when it reads an event whose data is not an
object, so the same session keeps working with commands that never read that
event. When only the cost calculation reads such an event, `context-score`,
`dashboard`, `drift`, `export --metrics --backend otlp`, `fingerprint`,
`replay --format html`, `sample`, `team-report` and `eval dataset auto --filter
cost-above:N` show the session as not priced instead of refusing it, as
described for each command. For example, `export --format otlp-genai` and
`temporal` pair events by
ID and do not read a tool_call that an error event pairs with.
`export --format temporal` checks the session's Temporal trace context first, so
a session without one keeps its `Temporal export failed` message. `optimize`
with `--base-url` and `--api-key` checks the events in its prompt before it sends
the request. When the LLM returns no patterns, `optimize` falls back to its
heuristics, which read more events, so it can refuse after it sent the request.
`freeze`, `regression`, `compliance-report`, `org-report`, and `compare` for
events other than decisions already stopped on these sessions with their own
error message and exit code 1, and they keep it.

`audit-readiness` does not refuse such a session. Its hash chain integrity
check fails when any event of a session has non-object data, and names the
session with the reason. `export --format eu-ai-act --all` refuses that store.
See [`audit-readiness`](#audit-readiness).

`list`, `inspect`, `tree`, `verify`, and `export --format json`, `ndjson`, or `csv`
keep working on these sessions. The export formats include the data as stored,
except that `json` and `ndjson` write a NaN or infinite number as `null`.
`policy backtest` and `policy coverage` keep working too. They list a tool
call with non-object data as `Tool: ? (malformed data)`, allowed, with no rule
evaluated. `mcp-scan` without `--session` scans the session's other events,
names the session and the event under `Not read in full`, and exits 1. See
[`mcp-scan`](#mcp-scan). `mcp-scan --session ID` refuses the session and names
the event.

`watch` keeps running when a live event that one of its checks reads has
non-object data. It skips the checks for that event, prints one line such as
`[watch] Skipped checks for one tool_call event because its data is a string,
not an object.` to stderr, and still counts the event. A `file_read` event is
read only while a `file_path matches` rule that has not fired is active. `watch
--compaction-checkpoint` refuses at startup when the session already has an
event with non-object data. `mcp-scan --watch` refuses at startup in the same
way and skips live events with non-object data with an `[mcp-scan]` line.

Without `--stream-otlp`, `watch --stream-to` sends a live event with non-object
data as stored. With `--stream-otlp`, watch turns each batch into spans and
leaves out each such event whose data the span converter reads, with one line
per event on stderr such as `[stream] Left one tool_result event out of the
OTLP stream because its data is an array, not an object.` The other events of
the batch are still sent. The converter reads `user_prompt`,
`assistant_response`, `llm_request`, `llm_response`, `tool_call`,
`tool_result`, and `error` data, but not the data of a tool_call that an error
event pairs with, so that tool_call and events such as `session_start`,
`decision`, and `file_read` stay in the batch. Leaving an event out can change
how the others pair, so the check repeats on the events that are left: when an
error event and the tool_call it pairs with both have non-object data, both are
left out. Nothing is sent for a session with no event left in the batch. If the
conversion still fails, watch prints one line such as `[stream] Could not
convert 4 events to OTLP spans (KeyError); they were not sent.`, which names
the exception type but never its message, and keeps sending later batches.

### Fields with the wrong type

When `data` is an object but a field inside it has the wrong type, commands read
that field as missing. Examples are a number where a tool name belongs, a string
where an arguments object belongs, and a list where a prompt belongs. The
command behaves as if the key were absent and keeps going, without a traceback
or an error message. A number field accepts integers and decimals. `true`,
`false`, and numeric strings such as `"12"` are not numbers, so they read as
missing too. `watch`, `mcp`, `compliance-report`, and `audit-readiness` read
fields the same way. `cognitive-debt` is the exception. It stops with an error
when a write event's tool name, path, or arguments have the wrong type, and it
counts the lines of text inside content stored as a list or an object.

Some output still prints the stored value as it is, for example the `share`
page, `export --format json`, the `otlp` and `otlp-genai` exports, `audit`,
`postmortem`, and the `compliance export` access log. Cost and token estimates
still count the stored size of each event.
`record` and `record-http` link a tool result or a JSON-RPC error to its call
only when the JSON-RPC id is a string or a number. With any other id they
forward both messages and record both events without the link.

The top-level event fields `duration_ms`, `event_id`, `parent_id`, and
`redacted` follow the same rule. A `duration_ms` that is not a number, or is
negative, NaN, infinity, or too large for a float, reads as missing. An
`event_id` or `parent_id` that is not a non-empty string reads as missing, so
no event links through it. Only `true` counts as `redacted`. The `otlp` and
`otlp-genai` exports still give each event its own span ID. `inspect`,
`sample`, and `export --format json`, `ndjson`, or `csv` keep the stored value,
except a `duration_ms` that reads as NaN or infinity, such as `NaN` or `1e400`.
`inspect`, `sample`, `json` and `ndjson` leave it out, and `csv` writes it as
`nan`, `inf` or `-inf`.
`validate` reports each such value as `event_schema_invalid`, and `org-report`
refuses any of them. `compliance-report` refuses an `event_id` or `parent_id`
that is not a string, an empty `event_id`, and a NaN or infinite
`duration_ms`. `share` refuses a NaN or infinite `duration_ms`, and
`share --assignment` refuses any `duration_ms` that is not a usable number.

---

## Sessions with unusable event timestamps

An event's `timestamp` is a Unix time in seconds, from 0 to
9999-12-30T00:00:00Z. The limit is the same in every time zone. On Windows it
can be lower, near the end of the year 3000. `agent-strace server` refuses an
event whose `timestamp` is not such a time (see
[server.md](server.md#api-reference)). In Python, `TraceStore.append_event`
and `append_events` raise `ValueError` for a NaN or infinite `timestamp` and
write nothing. A batch with one such event writes none of its events. A
session stored by an older version, or edited by hand, can still hold text,
`null`, `true`, an object, an array, NaN, infinity, a negative number, or a
time after 9999-12-30T00:00:00Z, such as a time in milliseconds. The commands
in the two lists below check the session first. If an event a command reads
has such a timestamp, the command writes one line to stderr and exits 1 before
it prints, writes, sends, or opens anything. The line looks like this:

```
Error: session event timestamp must be a Unix time in seconds: event 6 of 25 (tool_call) has a string timestamp; 5 more events have unusable timestamps
```

The message names the first such event by position and event type, and says
what kind of value its timestamp is: `string`, `null`, `boolean`, `object`,
`array`, `non-finite`, `negative`, or `out-of-range`. It counts every other
event in the session with an unusable timestamp. It never includes the value.
Commands that read more than one session name the session, for example
`Error: session c3d4e5f6a7b80003 event timestamp must be a Unix time in
seconds: event 3 of 7 (tool_call) has an array timestamp`.

These commands check every event of the session: `annotate --at`, `compare`,
`cost`, `diff`, `explain`, `export --format eu-ai-act`, `ocsf` and `atif`, `postmortem`,
`pr-comment`, `replay`, `review`, `share` without `--assignment`, `standup`,
`tenant report`, and `timeline`. `cost --tenant` checks each session it
prices. `replay` checks every event even when `--filter` or `--limit` hides
the bad one, and `replay --expand-subagents` checks every session it shows.

These commands check only the events they read, so the same session keeps
working when the bad event is one they never read:

- `a2a-tree --format json`: each `a2a_call` event in every session of the tree.
  The text tree reads no call timestamp, so it does not check.
- `compaction`: the first event and the `llm_request` event of each compaction
  it finds. It checks nothing in a session with no compaction.
- `compliance export`: `tool_call` and `error` events.
- `eval gate`: every event, when the config has `cost_usd`, or has
  `duration_seconds` and the session metadata holds no usable duration. It
  names the session.
- `eval run`, `eval compare`, and `eval ci`: each session they score. With
  `cost_under` in the config, they check every event, as `cost` does. With
  `duration_under` and no `cost_under`, they check the first and last events.
  They name the session.
- `export --backend langfuse`: `tool_call`, `tool_result`, `llm_request`,
  `llm_response`, and `error` events. It checks after the credentials and
  before it sends anything.
- `export --format otlp`: `user_prompt`, `assistant_response`, `decision`,
  `tool_call`, `tool_result`, `error`, `llm_request`, and `llm_response`
  events.
- `export --format otlp-genai` and `--format temporal`: the same types without
  `decision`.
- `oncall`: `tool_call` and `file_write` events.
- `sample`: the first and last events of each session it scores.
- `token-budget`: the first event and each `llm_request` event.
- `watch --compaction-checkpoint`, at startup: the first event and the first
  read of each file, even when no context is at the `--checkpoint-at` ratio
  yet, since every checkpoint the watch writes shows their times. It also
  checks the last `llm_request` event of the agent and of each subagent whose
  context is already at that ratio.

`audit-readiness` does not refuse such a session. Its hash chain integrity
check fails when any event of a session has an unusable timestamp, and names
the session with the reason. `export --format eu-ai-act --all` refuses that
store. See [`audit-readiness`](#audit-readiness).

`compliance export`, `share`, and `export --format otlp`, `otlp-genai`,
`temporal`, and `eu-ai-act` also refuse a session whose `started_at`, or
`ended_at` when set, is not a Unix time in seconds, with
`Error: session started_at must be a Unix time in seconds` or the same message
for `ended_at`. `compliance export` without a session ID and
`export --format eu-ai-act --all` name the session, as in
`Error: session <session-id> ended_at must be a Unix time in seconds`. For
`started_at`, both refuse first while they list the store, with
`Error: cannot read session <session-id>: started_at is not a usable time`.
`audit-readiness` fails its hash chain integrity check for a session whose
`ended_at` is set but not usable, and names the session with the reason.
`export --format temporal` checks the session's Temporal trace
context first, so a session without one keeps its `Temporal export failed`
message. `export <session-id> --backend langfuse` refuses a session whose
`started_at` is not a Unix time in seconds with the same `started_at` line. So
do `--scores` and `--metrics` without `--backend`, which send to Langfuse too.
Langfuse reads no `ended_at`. The check runs after the credentials check and
before anything is sent. With `--since`, the store listing refuses such a
session first, as [`export`](#export) describes. `a2a-tree --format json`
refuses a session of the tree whose `started_at` is not a Unix time in
seconds, with
`Error: session <session-id> started_at must be a Unix time in seconds`. It
checks the session's `a2a_call` timestamps first. It reads no `ended_at`, and
the text tree reads neither.

OTLP carries each time as an unsigned 64-bit count of nanoseconds, so the
latest time it can carry is 2554-07-21T23:34:33.709551615Z. A later time is
still a Unix time in seconds, and the other commands accept it. `export
--format otlp`, `otlp-genai`, and `temporal` refuse an event timestamp they
check, `started_at`, or `ended_at` when set, if it is past that time. They run
this check after the checks above, so a session those refuse keeps its
message. The line looks like this:

```
Error: session event timestamp is past the latest time OTLP can carry (2554-07-21T23:34:33.709551615Z): event 6 of 25 (tool_call); 5 more events have timestamps past that time
```

For the session times, the line is `Error: session started_at is past the
latest time OTLP can carry (2554-07-21T23:34:33.709551615Z)` or the same
message for `ended_at`. With `--include-subagents`, export checks every
session in the tree this way, once every session passes the checks above. The
line then names the session, such as `Error: session <session-id> ended_at is
past the latest time OTLP can carry (2554-07-21T23:34:33.709551615Z)`.
`a2a-tree --format json` refuses a `started_at` or an `a2a_call` timestamp
past that time in any session of the tree, once every session passes the
checks above. So an unusable time anywhere in the tree comes first. The line
names the session, such as `Error: session <session-id> event timestamp is
past the latest time OTLP can carry (2554-07-21T23:34:33.709551615Z): event 3
of 4 (tool_call)`. For `started_at`, the line is
`Error: session <session-id> started_at is past the latest time OTLP can carry (2554-07-21T23:34:33.709551615Z)`.
In one session, a past `started_at` comes before a past call.

A span ends at its start plus its duration. A `duration_ms` whose span would
end past that time reads as missing, so the span lasts 1 ms, as it does when
the duration is missing. A session with no `ended_at` ends its root span at
`started_at` plus `total_duration_ms`. A total whose root span would end past
that time reads as missing, so the root span ends at `started_at`. A 1 ms span
that starts less than 1 ms before that time ends at that time.
In `a2a-tree --format json`, a call `duration_ms` whose span would end past
that time reads as missing, so the call span ends at its start, as it does
when the duration is missing. A `total_duration_ms` whose agent span would end
past that time reads as missing too, so the agent span ends at its start.

`export --format otlp`, `otlp-genai`, and `temporal` also refuse a session
whose `meta.json` `tenant_id` the store would refuse. The store strips
whitespace from both ends of a tenant ID. It refuses a value that is not a
string, a string that is only whitespace, or a stripped string that is over
256 characters or holds a control character. The exports run this check last,
so a session the checks above refuse keeps its message. Nothing is written or
sent. The line gives the reason and never the value:

```
Error: session tenant_id must be a string
```

The other reasons are `cannot be empty`, `cannot exceed 256 characters`, and
`cannot contain control characters`. With `--include-subagents`, export checks
the tenant of every session in the tree once every session passes the checks
above. The line then names the session, such as `Error: session <session-id>
tenant_id must be a string`. An accepted `tenant_id` is exported stripped, so
`" acme "` exports `acme`. An empty `tenant_id` exports no tenant attribute.

`drift` and `fingerprint` skip a session whose first or last event has an
unusable timestamp, as they skip other sessions they cannot read. `baseline`
leaves the cost out for a session that `agent-strace cost` refuses: the session
adds no cost sample to `baseline update`, and `baseline check` does not compare
its cost. For an open session, `baseline check` measures the duration from the
event timestamps it can use, and reports no duration when `started_at` is not a
Unix time in seconds. `dashboard`, `context-score`, `team-report`, `export
--metrics --backend otlp`, and `eval dataset auto --filter cost-above:N` price
a session from its token usage and event sizes, not its timestamps, so they
still show its cost.

`watch --stream-otlp` leaves out each `user_prompt`, `assistant_response`,
`tool_call`, `tool_result`, `error`, `llm_request`, and `llm_response` event
whose timestamp is unusable or past the latest time OTLP can carry. It prints
one line per event on stderr, such as `[stream] Left one tool_call event out of
the OTLP stream because its timestamp is not a Unix time in seconds.` For a
timestamp past that time, the line is `[stream] Left one tool_call event out of
the OTLP stream because its timestamp is past the latest time OTLP can carry
(2554-07-21T23:34:33.709551615Z).` The lines follow the order of the batch. An
event that also has non-object data gets only this line. The other events of
the batch, and later batches, are still sent.

`watch --compaction-checkpoint` leaves a live event out of the checkpoint when
its timestamp is unusable and a checkpoint would show it: the first event, the
first read of a file, or the event that triggers a checkpoint. It prints one
line with its other checkpoint lines, such as `[watch] Left one file_read event
out of the compaction checkpoint because its timestamp is not a Unix time in
seconds.` The watch keeps running and passes the event to its other checks.

With `agent-strace server --dashboard`, the review, compare, share, and OTLP
actions answer 400 with the same message. The OTLP action checks the events
and session times that `export --format otlp` checks, including the latest time
OTLP can carry. The others check every event. After its checks, the OTLP action
also refuses a session whose `tenant_id` the store would refuse, with the same
message.

`health` and `skills` read an integer timestamp too large for a float as they
read infinity, and `compliance-report` reads it as it reads 1e300. Earlier
versions stopped with a traceback.

`lint` finds compactions without reading a timestamp, so its
`post-compaction-regression` rule runs on these sessions. Earlier versions
reported `Could not run 1 rule(s)` and exited 1 when the first event or the
`llm_request` event of a compaction had a string, `null`, object, array, or
too-large integer timestamp.

`list`, `inspect`, `tree`, `verify`, `stats`, `export --format json`, `ndjson`,
or `csv`, `tenant export`, and the events API keep working on these sessions.
Those that print a timestamp print it as stored, except that `inspect`,
`export --format json` and `ndjson`, `tenant export`, and the events API print
one that reads as NaN or infinity as `null`. `postmortem --list`, `compare
--rerun`, `cost --breakdown provider`, `annotate --event`, and `replay --tree`
do not check and work as before.

`tree`, `a2a-tree`, `budget-report`, and `curve` do not check before they price
a session. When they cannot price it, they count its cost as $0, as earlier
versions did. An unusable timestamp on the first or last event can cause that.

---

## Sessions with mismatched or unreadable events

A session directory holds one session. So that one session's or tenant's events
are never read as another's, the store refuses to read a session when:

- its `meta.json` has a `session_id` other than the directory name.
- an event has a `session_id` other than the directory name, including a number
  such as `5`. An event with no `session_id` belongs to the session.
- an event has a `tenant_id` other than the `tenant_id` in `meta.json`. When
  `meta.json` has no `tenant_id`, only the `tenant` commands refuse an event
  that has one, as described under [`tenant`](#tenant).

Most commands that read such a session write one line to stderr and exit 1
before they print, write, send, or open anything. The line names the session by
its directory and says which check failed:

```
Error: cannot read session c3d4e5f6a7b80003: event session ID does not match its directory
```

The tenant check says `event tenant does not match session metadata`. A
`meta.json` that names another session counts as [corrupt](#list), so its line
reads:

```
Error: session c3d4e5f6a7b80003 has a corrupt meta.json: metadata session ID does not match its directory
```

No line includes the session ID or tenant ID found in the files, event IDs, or
data values.

The store also refuses a session when a line of `events.ndjson` is not an event
it can read. The message gives the position of the first such line, says what
is wrong with it, and counts the other unreadable lines:

```
Error: cannot read session c3d4e5f6a7b80003: line 5 of events.ndjson is not valid JSON; 2 more lines are unreadable
```

A line is unreadable when it is not valid UTF-8, is not valid JSON, is JSON but
not an object (for example `is an array, not an object`), has no `event_type`,
or has an `event_type` that agent-strace does not know. A line that nests
objects and arrays more than 128 levels deep, the event object included, is
unreadable too (`is nested too deeply`), and so is a line with an integer too
long to read. The store never writes such an event: appending one raises an
error and writes nothing. An empty line
is skipped, but a line of spaces between events is not valid JSON. The message
never includes the line, its `event_type`, or the parser's message. When a
session has both a mismatch and an unreadable line, the message reports the
mismatch.

These commands refuse such a session with this line: `a2a-tree`, `audit`,
`compliance export`, `cost`, `diff`, `explain`, `export` in every format,
`health`, `inspect`, `lint`, `mcp-scan --session`, `policy backtest`,
`policy coverage`, `policy generate`, `postmortem`, `replay`, `share`,
`standup`, `stats`, `timeline`, `token-budget`, `tree`, and `why`. Some
commands print the
same message their own way:

- `compare`, `org-report`, and `pr-comment` print the message after their own
  prefix and exit 1. `annotate` prints it with no prefix and exits 1.
- `review` and `compaction` print it after their own prefix and exit 2.
- `freeze`, `regression`, and `export --backend langfuse` print the reason
  after their own prefix, which names the session, and exit 1. For example:
  `Could not freeze session <id>: line 5 of events.ndjson is not valid JSON`.
- `setup --verify --live` prints `Live capture verification failed:` and a
  sentence that names the session and gives the reason, and exits 1.
- `compliance-report` prints its own line, such as
  `Error: event session identifier mismatch`, and exits 1.
- `cognitive-debt` keeps `Error: trace input could not be read safely`, and the
  `tenant` commands keep `corrupt session in tenant store: <id>`.

`health`, `stats`, `standup`, and `lint` without a session ID read the newest
session, so they refuse when the newest session has a mismatched or unreadable
event. `lint --all` prints the report of every other session, then one `Error:`
line for each session it cannot read, and exits 1. `stats`, `standup`, and
`lint` treat a session with
[non-object event data](#sessions-with-non-object-event-data) the same way.

`compliance export` without a session ID and `export --format eu-ai-act --all`
read every session in the store. When the store refuses any of them, even one
outside `--since` or `--until`, they print the line for the first such session
by directory name and exit 1 before they print or write anything. So a bulk
export never leaves out a session or reports it as empty. They refuse the same
way when a session's `started_at` is not a usable time, or when the store holds
a symlink or a directory that is not a complete session. When the trace
directory itself is a symlink, pass the real directory with `--trace-dir`. To
export the store again, make the checks at the end of this section, then move
the session directory out of the store. For a corrupt `meta.json`, you can
follow the `backfill-meta` steps under [`list`](#list) instead.

`audit-readiness` does not refuse. Its hash chain integrity check fails and
names each session or store entry that makes the bulk exports refuse, with the
reason. See [`audit-readiness`](#audit-readiness).

`agent-strace server` answers `GET /sessions/<id>/events` for such a session
with 400 and `{"error": "<message>"}`. When `meta.json` names another session,
`GET /sessions/<id>` answers the same way (see
[server.md](server.md#api-reference)). For a mismatched or unreadable event,
`org-report --endpoint` then stops with
`org-report failed: collector request failed with HTTP 400` instead of
reporting without the session. With `--dashboard`, the session's events and its
review, compare, share, and OTLP actions answer 400 with the message. MCP tools
return an error result with it.

`list`, `validate`, `verify`, `freshness`, and `postmortem --list` keep working.
`verify` still checks the hash chain and reports where it breaks. `validate`
reports the session invalid and names the check that failed.

A session whose `meta.json` names another session is skipped the way
[`list`](#list) describes for a corrupt `meta.json`. `list` leaves it out, and
so do `health`, `stats`, `standup`, and `lint` without a session ID. So does
`GET /sessions`, so `org-report --endpoint` does not see it. Commands given its
ID, or a prefix that matches only that session, print the corrupt
`meta.json` line that [`list`](#list) shows. So does `a2a-tree` for a
sub-session. The bulk exports above refuse the store, and `audit-readiness`
lists the session.

`baseline update`, `budget-report`, `curve`, `dashboard --trend`, `inflation`,
`oncall`, `optimize`, `sample`, and `team-report` go on without the session's
events, as before. `oncall` lists no file from it and says on stderr how
many sessions it skipped. `mcp-scan` without
`--session` scans every line it can read, or none of a session with a
mismatched event, names the session and the reason under `Not read in full`,
and exits 1. See [`mcp-scan`](#mcp-scan). `dashboard` shows the session as not
priced. Earlier versions stopped
`dashboard` with a traceback when a line was not an object or had no
`event_type`. `watch`, `mcp-scan --watch`, and `skills` skip a line they cannot
parse.

When two IDs differ, do not edit one to match the other. The events may belong
to another session or tenant. Check instead how they got into this directory:
whether the directory was renamed, or copied or restored from another store,
and whether a script or a second agent wrote to it. For a tenant mismatch, check
which tenant each capture ran under (`AGENT_STRACE_TENANT_ID`). For an
unreadable line, check whether a crash or a full disk cut a write short, or the
file was edited. `verify` shows whether the events changed after they were
written. When `meta.json` names another session, make the same checks before
you follow the `backfill-meta` steps under [`list`](#list).
