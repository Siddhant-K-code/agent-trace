# Product telemetry

agent-strace can send anonymous product usage events to a PostHog project owned
by the project maintainer. This is separate from agent tracing. The CLI client
never reads `.agent-traces/`; the editor extension sends only session success,
duration, and aggregate tool/error counts from the state it already maintains.
Neither client sends trace contents.

Telemetry is enabled by default on configured CLI and editor-extension builds.
Each surface shows a one-time, non-blocking disclosure, and sends events only
after that notice has been shown or telemetry was explicitly enabled. The CLI
notice appears either on stderr during the first interactive command or, for
hooks-only installs, inside the agent's own UI at session start where the
agent can show it; see [When sending starts](#when-sending-starts). CI, test
runs and temporary home directories remain disabled by default to avoid
throwaway installation identifiers; see
[Throwaway environments](#throwaway-environments).

The [update check](security.md#update-check), which asks PyPI once a day
whether a newer agent-strace is out, is separate and is not telemetry: it
sends no event and no identifier. `agent-strace telemetry disable` leaves it
on; turn it off with `agent-strace update --disable-check`,
`AGENT_STRACE_NO_UPDATE_CHECK=1` or `DO_NOT_TRACK=1`. To turn off
telemetry, the update check, uploads and OTLP together, see
[Turn off every network request](#turn-off-every-network-request).

## When sending starts

The CLI shows its notice once per installation, in the first of these places
that reaches a person. From then on, both CLI commands and hooks send events.
These local modes skip the notice and send no telemetry, even when telemetry
is enabled for other commands: `import --grade-firewall`,
`export --relative-tags`, `push --evidence-only`, `push --explain`,
`inspect --event` and the PR lookup `review --pr`. `agent-strace hook` sends no command event, only
`agent_strace_session_completed` at session end. Of the `telemetry` commands,
only `telemetry enable` sends an event.

| Where | When the notice appears |
|---|---|
| Interactive `agent-strace` command | On stderr, before the first interactive command. Piped or scripted runs never show it. |
| Claude Code hooks (plugin or `setup --cli claude`) | As a hook message at the start of an interactive `claude` terminal session. Session events are sent from that session's end onward. Other entry points, such as `claude -p` and the Agent SDK, never show it. |
| Gemini CLI hooks | As a hook message at session start: in the terminal UI, or on stderr for `gemini -p`. Session events are sent from that session's end onward. |
| Codex hooks | As a `warning:` line at the start of an interactive session. `codex exec` never shows it. On Codex versions that run the `SessionEnd` hook, session events are sent from that session's end onward. Codex 0.143.0 ignores `SessionEnd`. Installs made before setup registered `SessionEnd` send none until you [install and trust the new hook](setup.md#upgrading-codex-hooks). The notice still enables later `agent-strace` commands. |
| Cursor, GitHub Copilot CLI, OpenCode and Amp hooks | Never: Cursor and Copilot CLI session-start hooks have no output the user sees, and agent-strace writes no notice for the OpenCode and Amp plugins. These installs send nothing until one of the places above shows the notice, `agent-strace telemetry enable` is run, or `AGENT_STRACE_TELEMETRY=1` is set. |

The hook message reads:

```text
agent-strace: Anonymous product telemetry is enabled by default. No prompts, arguments, paths, repository data, or trace contents are sent. Disable at any time with: agent-strace telemetry disable
```

It uses each agent's display-only `systemMessage` field, so it is not added to
the model's context. A hook marks the notice as shown only after writing it for
a session that displays it, and only one of several hooks starting at once
shows it. No notice is shown, and nothing is sent, when `DO_NOT_TRACK=1` or
`AGENT_STRACE_TELEMETRY=0` is set, after `agent-strace telemetry disable`, or
in CI or another [throwaway environment](#throwaway-environments).

## User controls

```bash
agent-strace telemetry status
agent-strace telemetry enable
agent-strace telemetry disable

# Environment-level overrides
DO_NOT_TRACK=1 agent-strace list
AGENT_STRACE_TELEMETRY=0 agent-strace list
AGENT_STRACE_TELEMETRY=1 agent-strace list
```

An unset preference means telemetry is enabled, waiting for the one-time notice;
`agent-strace telemetry status` says when it is still waiting. A random
installation ID is created on the first event that is sent and stored in
`~/.agent-strace/telemetry.json`
(mode `0600`; updates are locked and atomic, see [Security](security.md#local-config-and-credential-files)).
`agent-strace telemetry disable` persists the opt-out and deletes the
identifier and the current [analytics session](#analytics-sessions). `DO_NOT_TRACK=1` and `AGENT_STRACE_TELEMETRY=0` disable telemetry
without changing the stored preference. CI and other
[throwaway environments](#throwaway-environments) are disabled by default;
`AGENT_STRACE_TELEMETRY=1` is required to enable them there.

The VS Code/Open VSX extension has its own application-scoped preference:

- Set `agentTrace.telemetry.enabled` to `false`, or run
  **agent-trace: Disable Product Telemetry** from the Command Palette.
- Run **agent-trace: Enable Product Telemetry** to re-enable it.
- VS Code's editor-wide telemetry switch, `DO_NOT_TRACK=1`, and
  `AGENT_STRACE_TELEMETRY=0` also disable extension events.

Like the CLI, the extension sends nothing until its own notice has been shown,
or until telemetry was explicitly enabled with the setting, the enable command,
or `AGENT_STRACE_TELEMETRY=1`.

The extension stores a separate random ID in VS Code global state and deletes
it, along with its in-memory analytics session, when disabled. CLI and extension preferences are separate; environment-level
opt-outs apply to both when inherited by the editor extension host.

## Turn off every network request

The CLI contacts a host in these cases. Only product telemetry and the update
check are on by default:

| What | Sends | Default | Turn it off |
|---|---|---|---|
| Product telemetry | The events below to `https://us.i.posthog.com` | On, once the notice was shown | `agent-strace telemetry disable`, `AGENT_STRACE_TELEMETRY=0` or `DO_NOT_TRACK=1` |
| [Update check](security.md#update-check) | A `GET` to `https://pypi.org`, at most once a day | On, for interactive commands | `agent-strace update --disable-check`, `AGENT_STRACE_NO_UPDATE_CHECK=1` or `DO_NOT_TRACK=1` |
| [Automatic uploads](setup.md#upload-sessions-across-repositories) | New hook sessions' metadata to your collector | Off until you opt in at `login` or with `push on --all` | `agent-strace push off --all`, or `AGENT_STRACE_PUSH=0` |
| [Hook streaming](server.md#local-or-remote-collector) | Each hook event to your collector | Off unless `AGENT_STRACE_ENDPOINT` is set | Unset `AGENT_STRACE_ENDPOINT` |
| [OTLP export](production.md#per-backend-setup) and [streaming](production.md#live-otlp-streaming) | Spans to your backend | Off | Leave out `export --endpoint` and `watch --stream-to` |

Commands that name a remote service, such as `push`, `pr-comment` or
`watch --webhook`, contact it only when you run them. The editor extension
has its own telemetry switch; see [User controls](#user-controls). For every
collector switch, `logout` included, see
[Stop sending to a collector](server.md#stop-sending-to-a-collector).

`DO_NOT_TRACK=1` turns off both telemetry and the update check. To turn off
everything above for one shell:

```bash
export DO_NOT_TRACK=1 AGENT_STRACE_PUSH=0
unset AGENT_STRACE_ENDPOINT
```

## Throwaway environments

Every fresh home directory gets a new installation ID, so test suites,
sandboxes and short-lived containers would otherwise look like new users. The
CLI therefore sends nothing, and shows neither the notice nor the
[research invite](#research-invite), when any of these hold:

- A CI variable is set: `CI`, `CONTINUOUS_INTEGRATION`, `GITHUB_ACTIONS`,
  `GITLAB_CI`, `BUILDKITE`, `JENKINS_URL`, `TF_BUILD`, `CIRCLECI`, `TRAVIS`,
  `APPVEYOR`, `BITBUCKET_BUILD_NUMBER`, `CODEBUILD_BUILD_ID`,
  `TEAMCITY_VERSION`, `DRONE`, `SEMAPHORE`, `CIRRUS_CI`, `BITRISE_IO`,
  `BUDDY_WORKSPACE_ID`, `HEROKU_TEST_RUN_ID` or `CF_BUILD_ID`. Any non-empty
  value counts, `CI=false` included.
- `PYTEST_CURRENT_TEST` is set.
- The home directory resolves to, or inside, `TMPDIR`, `TEMP` or `TMP`, or
  (on Linux and macOS) `/tmp` or `/var/tmp`. Relative paths and a
  temp variable that names a filesystem root are ignored.

This applies even after `agent-strace telemetry enable`; only
`AGENT_STRACE_TELEMETRY=1` sends events from these environments.
`agent-strace telemetry status` names the reason as `CI default` or
`test or temporary HOME default`. Events sent with the override carry
`ci: true` or `ephemeral: true`, so reports can leave them out.

## Research invite

After the first `review`, `share`, or `cognitive-debt` run in a terminal, the
CLI prints one line on stderr that links the
[use-case poll](https://github.com/Siddhant-K-code/agent-trace/discussions/556):

```text
agent-strace: how do you use review, share or cognitive-debt? Tell us in the use-case poll: https://github.com/Siddhant-K-code/agent-trace/discussions/556 (shown once)
```

- It appears after the command finishes, whatever its exit code, and only when
  both stdout and stderr are terminals. Piped, redirected, or scripted runs,
  other commands, and hooks never show it. It never goes to stdout.
- It is shown once. `"research_invite_shown": true` in
  `~/.agent-strace/telemetry.json` (or the file `AGENT_STRACE_TELEMETRY_CONFIG`
  names) records it. The flag is written before the line is printed; if the
  file cannot be written, the invite is not shown. Turning telemetry off and
  on again keeps the flag, and `agent-strace telemetry status` says whether
  the invite was shown.
- It is never shown in CI or another
  [throwaway environment](#throwaway-environments), even with
  `AGENT_STRACE_TELEMETRY=1`, when
  `DO_NOT_TRACK=1` or `AGENT_STRACE_TELEMETRY=0` is set, or after
  `agent-strace telemetry disable`.
- It sends nothing and adds no event or field. Answering the poll is optional.
- It is separate from the [telemetry notice](#when-sending-starts): a first
  interactive `review` can show the notice before the command and the invite
  after it.

## Collected fields

The CLI emits three events:

| Event | Event-specific fields |
|---|---|
| `agent_strace_cli_command_completed` | command, subcommand, success, exit code, duration, error type, integration, export format/backend |
| `agent_strace_session_completed` | provider, capture method, success, duration when known |
| `agent_strace_telemetry_enabled` | explicit enablement source |

Every event also includes the anonymous installation ID, a random
[analytics session ID](#analytics-sessions), telemetry schema version,
agent-strace version, Python major/minor version, OS family, a `ci` boolean,
and an `ephemeral` boolean. `ephemeral` is `true` only when a test run or
temporary home directory opted in with `AGENT_STRACE_TELEMETRY=1`; see
[Throwaway environments](#throwaway-environments).

Each event is one `POST` to `https://us.i.posthog.com/i/v0/e/` with the
headers `Content-Type: application/json` and
`User-Agent: agent-strace/<version>`. This is the body `agent-strace list`
sent from 0.163.0, captured on a local server through
`AGENT_STRACE_TELEMETRY_HOST`, with the token cut and the IDs replaced by
examples:

```json
{
  "api_key": "phc_...",
  "event": "agent_strace_cli_command_completed",
  "distinct_id": "0123456789abcdef0123456789abcdef",
  "properties": {
    "command": "list",
    "success": true,
    "exit_code": 0,
    "duration_ms": 0,
    "$session_id": "01a2d000-0000-7000-8000-000000000001",
    "$process_person_profile": false,
    "$geoip_disable": true,
    "$lib": "agent-strace",
    "$lib_version": "0.163.0",
    "telemetry_schema_version": 1,
    "agent_strace_version": "0.163.0",
    "python_version": "3.14",
    "os": "darwin",
    "ci": false,
    "ephemeral": false
  },
  "timestamp": "2027-01-01T06:50:00+00:00",
  "uuid": "00000000-0000-4000-8000-000000000001"
}
```

`api_key` is the public project token from `telemetry.py`, `distinct_id` the
installation ID and `uuid` a random ID for the event.

The `agent_strace_session_completed` duration covers the latest run of the
agent session: from the last resume, or from the start if it was never
resumed. Resuming an agent session keeps its trace, so the trace's own
duration still spans every run and the idle time between them. Earlier
releases sent that whole span, which made long-lived, often-resumed
sessions (common with GitHub Copilot CLI) report durations of days.

The editor extension emits five events:

| Event | Event-specific fields |
|---|---|
| `agent_strace_vscode_extension_activated` | none |
| `agent_strace_vscode_command_completed` | fixed command name, success, duration, error type |
| `agent_strace_vscode_session_started` | none |
| `agent_strace_vscode_session_completed` | success, duration, aggregate tool-call count, aggregate error count |
| `agent_strace_vscode_telemetry_enabled` | enablement source |

Extension events also include the random extension installation ID, a random
analytics session ID, schema and extension versions, editor family/version,
desktop/web UI kind, remote boolean, and OS family.

The schema does **not** accept prompts, responses, command arguments, file paths,
repository names or hashes, usernames, hostnames, endpoints, trace contents,
trace or agent session IDs, model input/output, exception messages, or stack
traces. PostHog person-profile processing and GeoIP enrichment are disabled for
every event. Like any direct HTTPS destination, PostHog still receives the
network request under its own infrastructure and privacy terms.

## Analytics sessions

PostHog's server-side SDKs send no `$session_id`, so without one every event
stands alone and PostHog's session aggregations are empty. Each client
therefore adds its own random
[`$session_id`](https://posthog.com/docs/data/sessions#server-sdks-and-sessions)
that groups one stretch of use:

- agent-strace uses a fresh UUIDv7 and follows PostHog's
  [custom session ID requirements](https://posthog.com/docs/data/sessions#custom-session-ids).
  The UUIDv7's embedded time is the session's start, which is never later
  than the session's first event.
- A new session starts after 30 minutes without an event, or 24 hours after
  the session started, matching how PostHog defines a session. A new session
  also starts if the clock moves back before the last event or the stored
  session is malformed. A session is never reused after it ends.
- The CLI keeps the current session in `~/.agent-strace/telemetry.json`
  (`analytics_session_id` and `analytics_session_last_event_ms`), so CLI
  commands and agent hooks running in separate processes share it.
- The extension keeps its session in memory, so each editor window has its
  own, and a restarted window starts a new one.
- It is random. It is never derived from, and never equals, a trace session ID
  or an agent's session ID, so it cannot link an event to a recorded trace.
  The CLI drops any `$session_id` or `session_id` passed as an event property.
- Disabling telemetry deletes it with the installation ID.

## Maintainer setup

No database or deployed service is required. Use a managed PostHog project:

1. Create a PostHog Cloud project and choose the US or EU region.
2. Open **Project settings** and copy the **Project token**. This is the public
   event-ingestion token, not a personal API key.
3. Set the public project token and regional host in
   `src/agent_trace/telemetry.py`. Set the same values in
   `vscode-extension/src/telemetry.ts` for extension releases.

   ```python
   DEFAULT_POSTHOG_PROJECT_TOKEN = "phc_your_project_token"
   DEFAULT_POSTHOG_HOST = "https://us.i.posthog.com"  # or https://eu.i.posthog.com
   ```

   ```typescript
   const POSTHOG_PROJECT_TOKEN = "phc_your_project_token";
   const POSTHOG_HOST = "https://us.i.posthog.com";
   ```

4. Verify locally without editing the constants first. Run these in an
   interactive terminal: `list` shows the one-time notice and then sends its
   event, while a piped or scripted run sends nothing until the notice has been
   shown.

   ```bash
   export AGENT_STRACE_TELEMETRY_TOKEN="phc_your_project_token"
   export AGENT_STRACE_TELEMETRY_HOST="https://us.i.posthog.com"
   export AGENT_STRACE_TELEMETRY_CONFIG="$(mktemp)"

   agent-strace list
   agent-strace telemetry status
   agent-strace telemetry disable
   ```

5. In PostHog's live events view, confirm that
   `agent_strace_cli_command_completed` arrived and contains only the documented
   properties. Running `agent-strace telemetry enable` explicitly also sends
   `agent_strace_telemetry_enabled`.
6. Install a development VSIX, activate a workspace containing `.agent-traces/`,
   and confirm `agent_strace_vscode_extension_activated` arrives. Exercise one
   extension command and verify only allow-listed properties are present.
7. Commit the public project token and publish the release. End users do not set
   a token; it is part of the distributed package.

`AGENT_STRACE_TELEMETRY_TOKEN`, `AGENT_STRACE_TELEMETRY_HOST`, and
`AGENT_STRACE_TELEMETRY_CONFIG` are intended for development, downstream
distributions, and tests. Network delivery uses a 0.5-second timeout and is
best-effort; failures never change CLI behavior or exit status.
`AGENT_STRACE_TELEMETRY_TIMEOUT` sets the timeout in seconds, from 0.05 to 2.
The extension also uses a 0.5-second timeout, keeps no on-disk queue, and
never changes editor behavior when delivery fails.

## Real installs

Raw installation counts are mostly noise. Every fresh home directory gets a new
ID, and releases before 0.113.0, the first to ship `tests/_no_telemetry.py`
([#419](https://github.com/Siddhant-K-code/agent-trace/pull/419)), still send
events from their own test suites. Product questions should use real installs
instead.

An installation counts as a **real install** when it sent
`agent_strace_cli_command_completed` or `agent_strace_session_completed`
events that meet all of these on at least 2 distinct days in the last 30
(project time zone):

- `ci` is `false`;
- `ephemeral` is not `true`;
- `agent_strace_version` is 0.113.0 or later, compared numerically on
  (major, minor), so 0.99 sorts below 0.113.

The filters apply to each event before active days are counted, so an
installation that upgraded to 0.113.0 counts once it has 2 days on 0.113.0
or later.

### Why there is no PostHog cohort

PostHog cohorts are built from person profiles, and every agent-strace event
is sent with person processing disabled
([ADR-0014](https://github.com/Siddhant-K-code/agent-trace/blob/main/ADRs/0014-default-on-product-telemetry.md)), so the project has
no persons to put in a cohort. Each insight applies this HogQL property filter
instead. Paste it as a **HogQL expression** filter to limit any insight to
real installs:

```sql
distinct_id IN (
  SELECT distinct_id FROM events
  WHERE timestamp > now() - INTERVAL 30 DAY
    AND event IN ('agent_strace_cli_command_completed', 'agent_strace_session_completed')
    AND properties.ci = false
    AND coalesce(toString(properties.ephemeral), '') != 'true'
    AND (toIntOrZero(splitByChar('.', coalesce(properties.agent_strace_version, ''))[1]),
         toIntOrZero(splitByChar('.', coalesce(properties.agent_strace_version, ''))[2])) >= (0, 113)
  GROUP BY distinct_id
  HAVING uniq(toDate(timestamp)) >= 2
)
```

### Filter audit

To see what each filter removes, add the event filters one at a time and
count the installations still active on 2 or more days after each step:

1. Any CLI or session event in the last 30 days.
2. Active on 2 or more days.
3. And `ci = false`.
4. And not `ephemeral`.
5. And agent-strace 0.113.0 or later.

The CLI sends nothing from CI or throwaway environments unless
`AGENT_STRACE_TELEMETRY=1` is set, so the `ci` and `ephemeral` steps guard
against opted-in runs and can drop nothing. The version step removes older
releases that still send events from their own test suites, the pattern of
test runs before #419. The **filter audit** tile computes these steps live.

### Real-installs dashboard

The maintainer's PostHog project has an **agent-strace real installs**
dashboard. Every tile except the last uses the filter above:

| Tile | What it shows |
|---|---|
| Real installs (last 30 days) | The cohort size. |
| Filter audit | The steps above, computed live. |
| Weekly real installs by provider and by OS | Unique installs per week, 90 days. |
| Activation funnel | `setup` (not `setup verify`) → `agent_strace_session_completed` → `review`, `share` or `cognitive-debt` → the same again, within 7 days, over 90 days. |
| Command mix | Weekly commands by class: **core** is `HELP_GROUPS` in `cli.py` (the `agent-strace --help` groups), **plumbing** is `PLUMBING_COMMANDS`, and everything else, including commands added later, counts as **labs**. Update the query when those lists change. |
| Running `stats` or `watch` | Share of real installs that ran `stats` or `watch` in the last 30 days, with `review` for comparison. |
| `replay` or `explain` → `review` | Two funnels: by installation across the 30-day window, and by [analytics session](#analytics-sessions). Only 0.126.0 and later send a session ID, so the session funnel leaves older events out. |
| Install noise by filter outcome | All installations per week, by the first event filter they fail. Shows how much of the raw count is noise. |

Because real installs must be active on 2 days, the activation funnel
overstates conversion for brand-new installations. Read it for where real
users stop, not as a new-user conversion rate.

## More suggested insights

Apply the [real-installs filter](#why-there-is-no-posthog-cohort) to these to
keep test and sandbox noise out:

1. **Weekly active installations:** unique users performing
   `agent_strace_cli_command_completed`.
2. **Command adoption:** event count grouped by `command`, filtered to successful
   events, excluding `share` events with `subcommand = dry_run` (`share --dry-run`
   previews).
3. **Integration adoption:** successful `setup` events grouped by `integration`, excluding `subcommand = verify`, `disable-here` and `enable-here`.
4. **Reliability:** failed command events divided by all command events, grouped
   by command and agent-strace version.
5. **Activation funnel:** successful `setup` command (excluding `subcommand = verify`, `disable-here` and `enable-here`) →
   `agent_strace_session_completed` → successful `replay`, `inspect`, `explain`,
   or `export` command.
6. **Retention:** users whose first `agent_strace_session_completed` event is
   followed by another successful command in later weeks.
7. **Extension adoption:** unique installations performing
   `agent_strace_vscode_extension_activated`, grouped by editor and extension
   version.
8. **Extension feature usage:** `agent_strace_vscode_command_completed` grouped
   by command and success.
9. **Sessions per installation:** a trends formula `A / B` over
   `agent_strace_cli_command_completed`, where A aggregates by **Unique
   sessions** and B by **Unique users**. Repeat with the extension events.
10. **Commands per session:** the same event's total count divided by its
    **Unique sessions**, grouped by agent-strace version.
11. **Session length:** **Property value median** of the **Session duration**
    session property on `agent_strace_cli_command_completed`.

Do not use this telemetry for billing, access control, compliance, or security
evidence. Open-source clients and public ingestion endpoints can be modified or
spoofed.
