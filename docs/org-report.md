# Organization reporting

`agent-strace org-report` creates a monthly engineering digest without sending
trace content to a pricing or analytics service. It reports session volume,
covered-session estimated spend, attributed-identity coverage, team and
heuristic task-type breakdowns, and structural anomaly callouts.

`org-report` is a [labs](labs.md) command: `agent-strace labs` lists it.
Without `--month` it reports the current UTC month. It exits 0 on success.
A failure while reading traces or writing the report prints
`org-report failed: <reason>` on stderr and exits 1.

## Local shared directory

```bash
agent-strace --trace-dir /srv/agent-traces org-report --month 2026-08
agent-strace --trace-dir /srv/agent-traces org-report \
  --month 2026-08 --team workspace:payments --format html -o august.html
```

The local command reads the flat store and every workspace under the same
trace root. Identical session IDs in different workspaces remain separate
sessions. This filesystem root is the organization boundary. The command does
not read S3 or another object store directly; mount or synchronize that data
into a trace directory, or use the collector API.

Text output starts like this (three short synthetic sessions):

```text
January 2027 - Engineering AI Agent Report
================================================================
Scope: one shared trace directory and its workspace stores
Covered-session estimated spend (sonnet): $0.01
Sessions: 3
Average estimate/cost-estimated session: $0.00
Median estimate/cost-estimated session: $0.00
Cost estimate coverage: 100.0% (3/3 sessions)
Active attributed identities: 1
Identity attribution coverage: 100.0%
```

## Authenticated collector

```bash
export AGENT_STRACE_AUTH_KEY='ast_...'
agent-strace org-report --month 2026-08 \
  --endpoint https://collector.example.com \
  --ca-file /etc/agent-strace/private-ca.pem \
  --format json -o august.json
```

`--endpoint` is required for remote collector input. The command never implicitly uses
`AGENT_STRACE_ENDPOINT`, so a reporting job cannot silently switch from its
intended local source. Put the bearer key in `AGENT_STRACE_AUTH_KEY` or a
size-bounded `--auth-key-file`; do not place it in command history.

One collector instance and key is the organization boundary. Tenant, team,
and workspace tags are grouping metadata, not authorization. The command
probes the session-list endpoint without credentials and refuses to report if
the collector does not enforce authentication.

The URL must start with `https://` or `http://`. Plain HTTP is accepted
automatically only for `localhost` and loopback IP addresses; non-loopback
HTTP requires `--allow-insecure-http`. Collector URLs cannot contain user
information, queries, or fragments. Redirects and ambient HTTP proxies are
disabled so the bearer key is sent only to the explicitly named collector.
Responses and JSON nesting are bounded, and any malformed, truncated,
oversized, mixed-session, or mixed-tenant selected stream fails the complete
report.

## Scope and interpretation

The month is a half-open UTC range of session start times: `2026-08` includes
sessions whose `started_at` is from `2026-08-01T00:00:00Z` up to, but not
including, `2026-09-01T00:00:00Z`. A session that started on July 31 is left
out of August. Metadata is filtered by month and team before remote event
streams are fetched.

Each session is grouped under its team tag, else its workspace, else
`(unassigned)`. Team selection is exact:

- `--team tag:platform` selects the persisted team tag.
- `--team workspace:platform` selects the workspace.
- `--team platform` works when the name exists in only one domain and fails as
  ambiguous when it exists as both a team tag and a workspace. A name that
  matches nothing gives an empty report.

Cost values match `agent-strace cost` for the bundled model `--model` selects
(default `sonnet`): recorded token usage when the session has it, otherwise an
event-size estimate, priced at the pricing snapshot date recorded in the
report. Unknown or invalid costs
are excluded from spend, average, and median calculations, and cost coverage
shows the denominator. With no cost-estimated session, the averages and median
are `n/a` (`null` in JSON). They are not provider invoices or actual spend.

Attributed identities come only from persisted actor, engineer, user, git
author, OS-user, and hostname fields. The reporting machine's git config is
never consulted. Coverage and confidence counts show how much identity data
was available; they are not roster coverage.

Task types are keyword heuristics. Anomaly callouts compare group averages only
when the subject and at least three other eligible peers each have at least 3
cost-estimated sessions and 80% cost coverage. A team is called out at 1.5
times the median of its peers' averages or more, an identity at 2 times or
more. Lint signals are structural heuristics. Lint counts cover only sessions
where every lint rule ran (`lint_checked_sessions` per team); with none,
`lint_findings` and `sessions_with_lint_signals` are `null` in JSON rather
than 0. The report does not infer task completion, productivity, efficiency,
or causes.

Remote collector reports first read session metadata and then one event stream per
selected session. The input can change between these N+1 requests, so the
result is not a transactionally consistent snapshot. Local shared directories
can likewise change while read. Every output records this limitation.

## Output and privacy

```bash
agent-strace org-report --month 2026-08 --format text
agent-strace org-report --month 2026-08 --format json --anonymize -o report.json
agent-strace org-report --month 2026-08 --format html --anonymize -o report.html
```

JSON uses the `agent-strace-org-report/v1` schema and rejects non-finite
numbers. HTML is self-contained, contains no external assets, and escapes all
labels. File output is written atomically with private permissions and refuses
symlinked output paths.

Aggregate formats have no standalone session ID, filesystem path, branch,
tenant, hostname, or raw-event fields. Without `--anonymize`, team labels and
anomaly identity labels can appear, including a persisted `user@hostname`
identity. Use `--anonymize` before sharing outside the organization. With it,
complete team/workspace and identity labels become sorted report-local aliases,
such as `Team-001` and `Identity-001`; `(unknown)` and `(unassigned)` stay as
they are. Aliases are neither stable cross-report identifiers nor hashes of
the original labels.
