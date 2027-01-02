# Compliance evidence crosswalk

`agent-strace compliance-report` turns local runtime telemetry into a
privacy-minimized framework evidence crosswalk. It is an evidence-preparation
tool, not legal advice, a compliance determination, an attestation report or
opinion,
or an assessment of control design or effectiveness. Framework applicability,
operator role, system classification, retention sufficiency, and required
deployment documentation remain `not_assessed`.

This top-level command is intentionally separate from the legacy
`agent-strace compliance export` command. It has a different schema,
versioned manifests, conservative vocabulary, stronger snapshot validation,
and no compatibility dependency on the legacy builders.

## Generate a report

```bash
# AICPA Trust Services Criteria evidence crosswalk
agent-strace compliance-report --framework aicpa-tsc --since 90d \
  --output evidence.json

# OWASP Agentic Applications crosswalk as SARIF
agent-strace compliance-report --framework owasp-agentic \
  --since 2026-05-01T00:00:00Z --until 2026-08-01T00:00:00Z \
  --format sarif --output evidence.sarif

# Optional PDF projection
pip install 'agent-strace[pdf]'
agent-strace compliance-report --framework eu-ai-act --since 30d \
  --format pdf --output evidence.pdf
```

JSON and SARIF go to stdout unless `--output` is given, and PDF needs
`--output`. A written file is readable only by you. A `--policy` file that is
missing or not a JSON object exits 2. Other report errors, such as malformed
trace data, print `Error:` and exit 1.

Windows are strict, half-open UTC intervals: `[since, until)`. `--since`
takes `Nd` or `Nh`, a `YYYY-MM-DD` date (00:00 UTC), or an ISO time with an
offset such as `Z`; a time without an offset is refused. A relative
`--since 90d` is resolved against the exclusive end. Sessions are selected by
event time, so a long-running session contributes only its in-window events.
An eventless session is selected only when its metadata start is in the
window. Correlation never promotes a post-window result into in-window result
coverage; it is labeled as boundary context.

The command snapshots the flat store and every workspace store. Every event
stream is read once with bounded, no-follow file access and strictly parsed
before assessment. Malformed or unreadable trace data fails the complete
report because it cannot safely be classified as outside the window. Active
stores are not transactionally frozen, which is disclosed as a limitation.

## Read the vocabulary

Every mapping has exactly one status:

| Status | Meaning |
|---|---|
| `evidence_observed` | Relevant telemetry was recorded; this does not establish that a control is satisfied |
| `risk_signal` | An explicit recorded signal or labeled structural heuristic warrants review; it is not proof of a violation |
| `gap` | Expected telemetry is missing, ambiguous, outside the window, or only retrospective; it is not a compliance failure |
| `not_assessed` | The trace cannot support the assessment, or the relevant explicit signal was not recorded |

The report's `controls` list has one entry per control, with `control_id`,
`title`, `status`, `evidence_count`, `gap_count`, `signal_count`,
`evidence_sample`, `mapping_note` and `limitations`. For three short hook
sessions that read, edited and ran tests, `--framework owasp-agentic` gave:

```text
ASI01 not_assessed  ASI02 gap           ASI03 evidence_observed  ASI04 not_assessed  ASI05 gap
ASI06 not_assessed  ASI07 not_assessed  ASI08 not_assessed       ASI09 gap           ASI10 not_assessed
```

Tool calls are correlated with results and errors using event links. Missing,
orphaned, before-call, duplicate, reused, cross-window, and ambiguous links are
reported in coverage. A recorded result proves only that a result record
exists; it is not called successful without an explicit validated outcome.

Authorization is divided into three evidence types:

- A schema-validated `agent_trace_authorization` v1 record evaluated before
  the call is pre-action evidence. It is an object in the tool call's `data`
  with exactly these keys, and any other shape is an ambiguous record:

  | Key | Value |
  |---|---|
  | `schema` | `agent-strace-authorization/v1` |
  | `decision` | `allowed` or `denied` |
  | `mode` | `pre_action` |
  | `evaluated_at` | Epoch seconds, no later than the call's timestamp |
  | `policy_sha256` | `sha256:` and 64 lowercase hex digits |
  | `rule_id` | 1 to 128 characters, with no control, format or line separator characters |

- A uniquely linked approval sidecar is recorded approval context. Its
  timestamp ordering is reported, but it is not silently treated as a
  pre-action decision.
- `--policy FILE` is a bounded report-time evaluation. Results use
  `would_allow` or `would_deny` and include only the exact policy-byte digest
  and declared schema, not its path, rules, or contents.

No linked approval means authorization is uncovered. Duplicate, conflicting,
or incorrectly ordered records are ambiguous gaps. A later operation is
associated with a recorded denial only when its timestamp is at or after that
denial became effective.

## How tool calls are classified

Each tool call gets one or more categories. File writes, code execution,
network calls and inter-agent calls are sensitive, and so is a read of a
sensitive file such as `.env`. File writes and code execution are also change
activity. Tool names are matched without regard to case.

- **File read**: `Read`, `read_file`, `file_read`, `view`, `open_file`,
  `get_file_contents`, `grep` and `glob`, and an editor call such as
  `str_replace_editor` whose command is `view`. A read is of a sensitive file
  when any path it names is one, whichever argument holds it: `file_path`,
  `path`, `absolute_path`, `filePath`, `target_file`, `notebook_path` or
  `uri`.
- **File write**: `Write`, `Edit`, `MultiEdit`, `NotebookEdit`, `create`, `create_file`,
  `insert`, `replace`, `str_replace`, `search_replace`, `edit_file`,
  `file_edit`, `write_file`, `write_to_file` and `delete_file`, an editor
  call with any command but `view`, and the patch tools `apply_patch` and
  OpenCode's `patch`, however the patch is stored. These are the tools
  `audit` counts as edits. A `file_write` tool counts too.
- **Code execution**: a shell tool such as `Bash`, `shell`, `exec`,
  `exec_command`, `execute_command`, `run`, `run_command`, `run_in_terminal`,
  `terminal`, `powershell`, `execute` or `python`, and any other call with a
  `command` or `cmd` argument, such as Gemini's `run_shell_command` or
  Cursor's `run_terminal_cmd`. A read, an edit, a slash command (`Skill`,
  `SlashCommand`) and an MCP tool are not code execution. A package install
  in the `command` argument, such as `pip install`, is supply-chain activity.
- **Network**: a `fetch`, `http`, `request`, `web`, `web_fetch` or `curl`
  tool, or a `command` argument that holds a URL.
- **Inter-agent**: `Task`, `agent`, `subagent`, `spawn_agent`,
  `send_message`, `followup_task` or `delegate`, or any tool whose name
  holds `agent` or `delegate`.
- **Generic**: any other call.

An MCP tool, `mcp__<server>__<tool>`, counts as the tool its last part names
when that is a read tool, or a write tool with an underscore in its name,
such as `mcp__filesystem__write_file`. Any other MCP tool, such as
`mcp__x__edit` or `mcp__x__bash`, is generic unless the network or
inter-agent rules match it.

`--policy` checks each call the way [`agent-strace audit`](commands.md#audit)
does, and checks an MCP read or write tool as the tool it names. File read
rules cover every file read above, once for each local path it names,
except a `get_file_contents` call, a URL such as `https://`, and the search
pattern of an MCP `grep` or `glob`. File write rules cover the tools `audit`
counts as edits. Command and network rules cover every code execution call
above, except a `task` call and an `execute` or `python` call with no
`command` or `cmd` argument. Other calls, a `file_write` call among them,
are `not_covered`.

## Privacy and integrity

Session and persisted identity values become deterministic report-local
aliases. Evidence never emits trace paths, resource paths, destinations,
URLs, commands, prompts, raw identifiers, policy rule names, or result/error
contents. Secret and redaction detection contributes counts only. Framework
source and licensing URLs remain visible as public citations.

Integrity is reported without overstating local hash links:

- `empty`: no event records;
- `legacy`: all expected links are absent;
- `partial`: some expected links are absent;
- `broken`: a recorded link does not match, including a nonempty first link;
- `unanchored`: local links are internally consistent but have no independent
  external anchor.

## Framework manifests

Installed manifests are strict JSON with a semantic mapping version and a
SHA-256 digest verified by the packaged index. `--rescan installed` explicitly
reuses that installed manifest; bare `--rescan` does the same offline.
`--rescan FILE` uses one explicit local
manifest after the same strict validation. Neither mode downloads updates or
performs dependency vulnerability, CVE, provenance, or SBOM analysis.

- `aicpa-tsc` is an original evidence crosswalk referencing selected AICPA
  Trust Services Criteria identifiers. Criterion wording is not reproduced.
  It is not an attestation report or opinion. The CLI accepts only
  `aicpa-tsc`; consult the official source and licensing requirements in the
  manifest before using the crosswalk.
- `owasp-agentic` maps ASI01 to ASI10 from the OWASP Top 10 for Agentic
  Applications 2026. The adapted manifest is CC-BY-SA-4.0; attribution and
  changes are recorded in
  [`src/agent_trace/frameworks/THIRD_PARTY_NOTICES.md`](https://github.com/Siddhant-K-code/agent-trace/blob/main/src/agent_trace/frameworks/THIRD_PARTY_NOTICES.md).
- `eu-ai-act` cites Regulation (EU) 2024/1689 consolidated as of 2026-07-27
  and Regulation (EU) 2026/1744. Applicability and the dates that apply to a
  particular role or deployment are always unassessed.

## Formats and reproducibility

Authoritative JSON includes two digests. `report_digest` covers the complete
canonical envelope except itself. `evidence_digest` excludes generation time
and covers the manifest digest, resolved window, policy provenance, coverage,
control assessments, and minimal authorization timeline. Re-running identical
evidence with the same window and manifest keeps the evidence digest stable.

SARIF 2.1.0 emits only controlled, location-free messages for risk signals and
gaps. PDF is an optional ReportLab projection and embeds both JSON digests and
the limitations. Characters outside the Base-14 WinAnsi repertoire are
rendered as visible `\uXXXX` or `\UXXXXXXXX` escapes, so text is never silently
dropped or substituted. Always preserve the authoritative JSON alongside a
projection used in another system.
