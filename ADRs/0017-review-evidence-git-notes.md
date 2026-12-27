# ADR-0017: Review Evidence in a Git Note

**Status:** Accepted
**Date:** 2026-11
**Deciders:** Siddhant Khare

## Context

`agent-strace review` grades a pull request from the sessions in the trace
directory. The trace directory writes its own `.gitignore`, so sessions stay
on the author's machine and the GitHub Action finds none on the pull request.
With no session, every finding is `inconclusive` at `low` confidence, and the
Action posts a comment only when external evidence shows agent involvement.

Getting sessions to CI today means one of these:

- Committing `.agent-traces/`. Event logs can hold prompt and tool content,
  and they become part of the repository history for good.
- Uploading them as a workflow artifact from another job. An artifact belongs
  to one workflow run, so the pull request job cannot find it without extra
  plumbing.

Other tools keep agent provenance next to commits instead:

- git-ai stores authorship in `refs/notes/ai` and carries the notes through
  rebase and squash.
- Entire writes checkpoints under `refs/entire/checkpoints/` and links them
  with an `Entire-Checkpoint` commit trailer.
- SpecStory's survey of git provenance recommends a tool-named ref under
  `refs/notes/`.

The review needs much less than a trace: the five findings, which sessions
backed them, and enough to recheck those sessions later.

## Decision

The author publishes the review findings to a git note, and CI reads that
note when the trace directory has no session.

### Ref and schema

- The ref is `refs/notes/agent-strace`. Each note is one JSON object on one
  line, attached to the commit that was HEAD when it was published.
- Fields:

  | Field | Contents |
  |---|---|
  | `schema` | `agent-strace.review-note` |
  | `schema_version` | `1` |
  | `tool` | name and version of the publisher |
  | `published_at` | Unix seconds |
  | `head` | the commit published for |
  | `head_patch_id` | stable `git patch-id` of `head`, or null |
  | `branch` | the branch reviewed, or null |
  | `commits` | `head` first, then the `--commits` range |
  | `sessions` | ID, link, event count, SHA-256 of the event lines, chain state |
  | `findings` | the five findings: status, confidence, source, detail, scope paths |
  | `code_state` | optional: whether the tested code is the code in `head`, up to 50 changed paths, and how many tested files `head` does not have |

- Text is clipped and made inert before it is written. Prompt and tool
  content are not copied; the detail is the same text the PR comment shows.
- Readers ignore unknown keys, so later versions can add fields. Removing or
  renaming a field, or changing its meaning, raises `schema_version`. A reader
  treats a newer version as unsupported and does not use the note.
- `git notes append` or the `cat_sort_uniq` merge strategy can leave several
  objects in one note. A reader parses up to 8 and uses the newest
  `published_at`.

### Publishing

`review --publish-note` writes the note for the report it just built. It
publishes only sessions linked by `explicit` or `branch`. A weak link
(`commit_time`, `latest`) is refused, since it may name another change's
session. The author then runs `git push origin refs/notes/agent-strace`.

### Lookup

`review --from-note` and `pr-comment --review --from-note` read the note only
when no session is linked. The head commit is the pull request head from the
CI event, else HEAD. The commits checked are the head, then the non-merge
commits of `--commits`, newest first. For each commit:

1. A note attached to it is used. On the head this is a `note` link, or
   `note_rewritten` if the note names another head: `notes.rewriteRef`
   copied it on amend or rebase.
2. Otherwise, a note whose `head_patch_id` equals the commit's patch ID is
   used: a `note_patch_id` link. This finds the note after a rebase or a
   force-push that kept the change.

A note on an older commit of the range is a `note_commit` link. `note_commit`
and `note_patch_id` are weak links, as `commit_time` is: evidence confidence
drops to `low`. The report says how many of the commits checked the note
names, so a reviewer can see when newer commits are not covered.

The patch ID pins every diff option and config key that changes its input,
so the author's machine and CI compute the same ID for the same change. It
uses full object IDs, so a binary change does not depend on `core.abbrev`.

A note attached to a commit that is not a valid review note makes the lookup
stop with `unsupported`. It does not fall through to a patch-ID match, so a
broken note on the head is reported, not hidden by an older note.

### The note is untrusted input

A note can come from a fork, and anyone who can push the notes ref can write
any bytes. The reader:

- Checks the blob size with `git cat-file --batch-check` before reading it,
  and refuses more than 64 KiB. The patch-ID scan reads at most 2,000 notes
  and 16 MiB.
- Requires strict UTF-8 JSON. `NaN`, `Infinity`, a float that overflows, an
  integer longer than 20 digits, a duplicate key, and nesting deep enough to
  raise `RecursionError` all make the note unsupported.
- Type-checks every field: commit IDs are lowercase hex, session IDs pass the
  store's ID check, enums are from fixed sets, text is printable and within a
  length limit, each finding appears exactly once.
- Uses no part of a note that fails any check.
- Prints note text to a terminal through `inert()` and escapes it in Markdown.

### The Action

With `review: "true"` and no session in `trace-dir`, the Action fetches
`refs/notes/agent-strace` and passes `--from-note`. It fetches from the
pull request's head repository: `origin`, or the fork over HTTPS. It checks
the fork name and server URL first. A failed fetch is not an error; the
review reports that no note was found. `review-note: "false"` turns this off.

A comment is posted when a note was used, as it is when external evidence
shows agent involvement. Fork pull requests still skip the comment.

### What `verify --note` can check

`verify --note [REV]` reads the note on REV and compares it with the local
sessions it names. For each session it reports one of:

- `match`: the event log has the same lines.
- `extended`: the first N lines match and more were added.
- `differs`, `missing` or `unreadable`.

It also reports the hash-chain state. It cannot re-derive the findings: the
findings logic changes between versions, and a session can be redacted after
publishing. It answers "does this note describe the sessions I have?", not
"are these findings right?".

### Signing

Notes are unsigned in version 1. Signing is deferred: it needs a key
distribution story (`ssh-keygen -Y sign` with an allowed-signers file is the
likely path), and an unsigned note must stay readable either way. A signed
note would add a field; an unsigned one keeps working.

## Trust model

The trace-backed review derives its findings in CI from the event log. The
note-backed review shows findings that the author's machine computed and
reported. CI cannot recheck them without the trace.

- A note can change the check result:
  - With no session, every finding is `inconclusive` at `low` confidence. The
    default threshold passes, and a stricter one such as
    `--fail-on inconclusive --min-confidence low` fails.
  - A note can turn that failure into a pass, and a note with `present`
    findings passes any threshold.
- A note can also cause a PR comment to be posted where none would be.
- A note's findings are self-reported and easier to fake than a committed
  event log. Faking a note means editing a short JSON object. Faking a log
  means writing events from which the check derives the findings.
- On a fork pull request, the fork's owner controls the note completely.

So the report never presents note findings as CI's own:

- Every rendering states "Reported by the author's machine, not derived in
  CI. Unsigned; CI could not re-check it against a trace."
- Each finding's source starts with "review note from the author's machine".
- The JSON marks the note `reported_by: author` and `signed: false`.

Teams that make the check required with a stricter threshold, and do not
accept the author's statement, set `review-note: "false"`.

## Alternatives considered

- **Commit the traces.** Gives CI the full log, but puts prompt and tool
  content in history for good. It stays supported for teams that want it.
- **Workflow artifacts.** Tied to one run and one workflow, and not visible
  to a local `git log`. Rejected as the default path.
- **A custom ref per checkpoint plus a commit trailer** (Entire's design).
  The trailer has to be in the commit message when the commit is made, so a
  review cannot be added after the fact, and custom refs are not carried by
  `notes.rewriteRef`. Rejected.
- **Share git-ai's `refs/notes/ai`.** Its schema is another tool's.
  Writing to it would collide with git-ai. Rejected in favour of a ref named
  for this tool.
- **One note per session instead of per commit.** The reviewer's question is
  about a commit. A per-commit note keeps lookup a single `git notes list`.

## Consequences

- A pull request can be reviewed without committing traces. The author's
  workflow gains two commands: `review --publish-note` and pushing the ref.
- `actions/checkout` does not fetch notes, so the Action fetches the ref
  itself. A patch-ID match needs the commits in the clone; a head match does
  not.
- Notes are not shown on GitHub, and a squash merge does not carry them to
  the base branch. They describe the pull request, not the merged result.
- Two machines publishing to the same ref conflict on push. The docs give
  the fetch and `git notes merge` recipe.
- The storage format of `.agent-traces/` does not change.

## Accepted (2026-11)

What shipped:

- v0.129.0: `review --publish-note`, `review --from-note`,
  `pr-comment --review --from-note`, `verify --note`, and the Action's
  `review-note` input.
- v0.130.0: the Action's `review-fetch-agent-refs` input. It fetches
  `refs/notes/ai` and the Entire checkpoints that commit trailers name, from
  the same repository as the note.
- The GitLab CI/CD component `templates/agent-review.yml`. On merge request
  pipelines it fetches the note, `refs/notes/ai` and the named Entire
  checkpoints, then runs `review --from-note`. The Azure Pipelines and
  Bitbucket Pipelines snippets in `docs/review.md` fetch the note and the
  checkpoints from `origin`.

Signing is still deferred.
