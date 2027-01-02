# Setup

Three ways to capture agent sessions. Pick the one that matches your agent.

For [Amp](amp.md), use the project plugin example to record threads and check one Python test run before a push, or connect the MCP server to read existing traces.

To upgrade later, run `agent-strace update`: it shows what changed and upgrades through uv, pipx or pip, whichever installed it ([update](commands.md#update)). See [Upgrade, move or remove](#upgrade-move-or-remove) for the agents that need a step after an upgrade, and for removing the hooks.

---

## Option 1: CLI hooks (recommended)

To install capture once per machine for every developer, with metadata-only
defaults, see [Platform-team install](platform-install.md).

Captures only the lifecycle events each CLI exposes through its hooks, so coverage differs by provider. For example, GitHub Copilot CLI hooks carry no response text, and Claude Code hooks report no token usage. The [capture matrix](capture-matrix.md) lists what Claude Code, Codex, Copilot CLI, Copilot cloud agent and the OpenCode plugin capture, their known gaps and the provider version each entry was verified with. Gemini CLI, Cursor (now Grok Build) and the Amp plugin are not in the matrix, so `health` assesses no provider limitations for them ([Agents without an entry](capture-matrix.md#agents-without-an-entry)); Cursor coverage depends on the native events Grok Build emits.

Claude Code users can install the
[native agent-trace plugin](claude-code-plugin.md) instead of copying hook
configuration into settings files. The plugin also loads the trace analyst
agent and agent-trace skill. OpenAI Codex users can likewise install the
[Codex plugin](codex-plugin.md), which loads the same hooks and the skill. Use
the plugin or `agent-strace setup --cli codex`, not both.

```bash
# Generate Claude Code hooks config
agent-strace setup
# Check the hooks you added to Claude Code settings
agent-strace setup --cli claude --verify
# After one local session, verify that matching events were recorded
agent-strace setup --cli claude --verify --live

# Save custom hooks first. Codex setup replaces hooks.json.
agent-strace setup --cli codex
# Check installed Codex config and executable
agent-strace setup --cli codex --verify
# Review and enable the commands in Settings > Hooks (app) or /hooks (terminal).
# Finish a new session in this repository, then check capture.
agent-strace setup --cli codex --verify --live

# Install Gemini CLI extension hooks
agent-strace setup --cli gemini

# Install Cursor (now Grok Build) project hooks
agent-strace setup --cli cursor

# Install GitHub Copilot CLI user-level hooks
agent-strace setup --cli copilot

# Configure all supported hook integrations
agent-strace setup --cli all

# Every agent on this machine, recording only inside git repositories
agent-strace setup --global
# Turn those global hooks off in this repository
agent-strace setup --disable-here

# Trusted local traces only: disable secret redaction
agent-strace setup --no-redact
```

`agent-strace setup` prints the hooks JSON and the file to add it to: `~/.claude/settings.json` (user-level, applies to all projects), or `$CLAUDE_CONFIG_DIR/settings.json` when that variable is set:

```json
{
  "hooks": {
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "agent-strace hook user-prompt" }] }],
    "PreToolUse": [{ "matcher": "", "hooks": [{ "type": "command", "command": "agent-strace hook pre-tool" }] }],
    "PostToolUse": [{ "matcher": "", "hooks": [{ "type": "command", "command": "agent-strace hook post-tool" }] }],
    "PostToolUseFailure": [{ "matcher": "", "hooks": [{ "type": "command", "command": "agent-strace hook post-tool-failure" }] }],
    "Stop": [{ "hooks": [{ "type": "command", "command": "agent-strace hook stop" }] }],
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "agent-strace hook session-start" }] }],
    "SessionEnd": [{ "hooks": [{ "type": "command", "command": "agent-strace hook session-end" }] }]
  }
}
```

Then use Claude Code normally. Sessions appear in `.agent-traces/`.

These hooks record session start and end, prompts, the final response, tool calls and results, and failed tools. They record no token usage, no subagent start or stop events, and no result for a tool denied at the permission prompt. See the [capture matrix](capture-matrix.md#claude-code) for the verified Claude Code version and every known gap.

To keep traces somewhere else, set `AGENT_TRACE_DIR` (a relative path resolves against the working directory). Hooks write there, and `list`, `replay`, `health` and the other commands read from there unless you pass `--trace-dir`. An empty value is treated as unset. See [global options](commands.md#global-options).

Traces can contain prompts and tool output, so `.agent-traces/` writes its own `.gitignore` and stays out of git by default. To commit a trace deliberately, use `git add -f`.

Anonymous product telemetry is separate from traces and sends nothing until its one-time notice has been shown. Claude Code, Codex, and Gemini CLI hooks show that notice once, inside the agent's UI at session start; Cursor and GitHub Copilot CLI hooks cannot show it, and the OpenCode and Amp plugins do not. See [When sending starts](telemetry.md#when-sending-starts).

```bash
agent-strace list     # list sessions; Tools counts hook tool calls, LLM stays 0 for hooks
agent-strace replay   # replay the latest
agent-strace explain  # plain-English summary
```

Besides the events, a session start records the setup the session began with, and the start and end both record the git working tree:

- `hook_config`: the hook config files in use, with digests, so `health` can say when they changed since the previous session. Amp sessions have none.
- `config_inventory`: for Claude Code, Codex and Copilot CLI, the instruction files, skills, plugins and MCP servers, as digests. See [Recorded setup](commands.md#recorded-setup).
- `working_tree`: in a git repository, the files that differ from `HEAD`, so `health`, `explain` and `review` can list a file that a shell command changed with no file event. Git stops after 1 second at the start and 0.8 seconds at the end. It is not recorded with `--metadata-only` or when `AGENT_STRACE_ENDPOINT` is set. Set `AGENT_STRACE_WORKING_TREE=0` in the agent's environment to turn it off. See [Recorded working tree](commands.md#recorded-working-tree).

No file content is stored. To give sessions ticket IDs, set `AGENT_STRACE_TICKET` or add ticket patterns; see [`list`](commands.md#list). The [trace schema](trace-schema.md#fields-the-hooks-add) lists the other fields the hooks add.

### Upload sessions across repositories

Hooks save recordings locally. Each repository can have its own
`.agent-traces/` directory. Signing in from your home directory can show
an empty list even when those repositories contain sessions.

If you already signed in, check the saved collector with
`agent-strace login --status`. Otherwise replace the example URL with your
collector and run `agent-strace login --endpoint https://collector.example.com`.
Signing in does not upload your recordings.

**New sessions.** With [hooks installed](#global-setup), opt in at login or
run `agent-strace push on --all` and confirm. Metadata uploads can start
on the first hook in a new session, including in future projects. To keep a
directory local, run `agent-strace push off` in that exact directory before
starting a session. Use `agent-strace push on` there to allow it again.
To stop automatic uploads everywhere, run `agent-strace push off --all`.
Leave `AGENT_TRACE_DIR` and `AGENT_STRACE_WORKSPACE` unset for this
workflow. Custom stores need a manual push.

**Existing recordings.** Choose the directories that contain your
repositories. Discovery only reviews local files. For example, from home,
if your repositories are under `~/src`, run

```bash
agent-strace push --discover ~/src --dry-run
agent-strace push --discover ~/src
agent-strace push --all --dry-run --show
```

Enter project numbers to toggle them or press Enter to accept the list.
New projects start on, and previous exclusions stay off unless you change
them. The last command previews the metadata on your terminal. When ready,
run `agent-strace push --all` to upload reviewed sessions of any age.
See [push](commands.md#push) for multiple roots, project controls, retries
and the exact fields sent.

### Global setup

`agent-strace setup --global` writes user-level hooks for every agent at once, so each repository you work in is recorded without its own setup. The hooks record only inside git repositories, into `.agent-traces/` in the agent's working directory, as other hooks do. An agent started in a subdirectory of the repository writes there, not at the repository root, so run `list`, `health` and `review` from the same directory.

**Save any custom Codex hooks first.** Global setup replaces the user-level `hooks.json` file unless the agent-trace Codex plugin is enabled.

```bash
agent-strace setup --global              # every agent in the table below
agent-strace setup --global --cli codex  # one agent
agent-strace setup --verify --global     # what records in this directory, per agent
agent-strace setup --disable-here        # turn global hooks off in this repository
agent-strace setup --enable-here         # turn them back on
```

| Agent | What `--global` writes |
|---|---|
| Claude Code | Merges into `$CLAUDE_CONFIG_DIR/settings.json` or `~/.claude/settings.json`. Other keys and hooks stay; agent-strace hooks already there are replaced. The first run that changes the file copies it to `settings.json.agent-strace.bak`. If the agent-trace Claude Code plugin is enabled there, it writes nothing for Claude Code and says how to switch |
| OpenAI Codex | `$CODEX_HOME/hooks.json` or `~/.codex/hooks.json`, as `--cli codex` does, including the plugin check and the backup |
| Gemini CLI | The user extension, as `--cli gemini` does |
| Cursor (Grok Build) | Merges into `~/.cursor/hooks.json`, like Claude Code. Cursor reads user hooks only from `~/.cursor`, so `--global` ignores `CURSOR_CONFIG_DIR` |
| GitHub Copilot CLI | `$COPILOT_HOME/hooks/agent-strace.json` or `~/.copilot/hooks/agent-strace.json`, as `--cli copilot` does, including the plugin check |
| OpenCode | The user plugin, as `--cli opencode` does |

Setup reads every file it merges before it writes anything, so a file it cannot parse stops the whole run with nothing written. `--cli` picks one agent. Without it, or with `--cli all`, `--global` covers all six agents, OpenCode included. `--redact` and `--no-redact` work as usual.

Each command carries a `--scope user` argument, for example `agent-strace hook --scope user pre-tool`. That argument is what makes a hook global. Hooks without it, such as project hooks, plugin hooks or hooks you pasted yourself, behave exactly as before. `setup --cli codex`, `gemini`, `copilot` and `opencode` write the same user-level files as `--global`, so running one of them again without `--global` turns that agent's hooks back into ordinary user-level hooks that record everywhere.

A global hook does nothing when:

- The agent's working directory is not inside a git repository. Set `AGENT_STRACE_SCOPE=all` in the agent's environment to record there too. The OpenCode plugin uses its own `AGENT_STRACE_OPENCODE_SCOPE=all` for this.
- The repository or folder is turned off (see below).
- The repository has its own agent-strace hooks for that agent, in the working directory or any parent up to the repository root: `.claude/settings.json` or `.claude/settings.local.json` (hooks, or the agent-trace plugin enabled), `.codex/hooks.json`, `.gemini/settings.json`, `.cursor/hooks.json`, `.github/hooks/*.json` (including the [Copilot cloud agent](#copilot-cloud-agent) hooks), or an `.opencode/plugins/` file setup wrote. The project copy records and the global copy steps aside.

After `setup --global`, [review and trust new or changed Codex hooks](#trust-the-hooks-and-verify-capture) in **Settings > Hooks** in the app or `/hooks` in the terminal.

A folder counts as inside a git repository when it or a parent holds `.git`. The opt-outs in git config are read with `git`, so without a `git` binary they read as unset. If your home directory is itself a git repository, such as a dotfiles checkout, every folder under it counts as inside one. A project copy counts even when the agent ignores it, for example hooks in a Codex project you have not trusted, so the global copy steps aside there too.

#### Turning global hooks off

`agent-strace setup --disable-here` runs `git config --local agent-trace.enabled false` in the current repository, which covers every worktree of that clone. `agent-strace setup --enable-here` removes it again. Neither writes a file inside the repository.

To turn repositories off across every clone, or whole folders, add rules to `$XDG_CONFIG_HOME/agent-trace/settings.json` or `~/.config/agent-trace/settings.json`:

```json
{
  "repos": {
    "github.com/org/repo": { "enabled": false },
    "github.com/client-org": { "enabled": false }
  },
  "folders": {
    "~/personal/": { "enabled": false }
  }
}
```

A `repos` key is a remote URL or `host/owner/repo`, or `host/owner` for a whole owner. It is compared with the repository's `origin` after dropping the scheme, user, port and `.git` and ignoring case. For an SSH remote, a host alias from `~/.ssh/config` is resolved with `ssh -G`, so `git@work:org/repo` matches `github.com/org/repo` when `Host work` has `HostName github.com`. A `folders` key is an absolute path or starts with `~`. The longest matching key wins.

The first rule that applies decides:

1. `agent-trace.enabled` in the repository's local or worktree git config (what `--disable-here` and `--enable-here` set).
2. A matching `repos` rule.
3. A matching `folders` rule.
4. `agent-trace.enabled` in your global or system git config.
5. Otherwise, global hooks record.

If the settings file cannot be read or is not valid, global hooks record nothing until it is fixed, and `setup --verify --global` says why and exits 1.

#### Checking what records

`agent-strace setup --verify --global` reports, for the current directory, whether global hooks are on and which rule decided, then one line per agent: global, project, project shadowing global, user-level hooks that are not global, plugin or managed. It warns when two copies would both record, when the Grok Build desktop app would also run your Claude Code hooks (see [Recording one session twice](#recording-one-session-twice)), and when the repository commits the Copilot cloud agent hooks while you have user-level Copilot CLI hooks. Add `--cli` to check one agent. It reads only; it does not check the agent-strace executable like `--verify --cli claude` does.

#### Two copies of one hook

`--scope user` makes a global command differ from every other agent-strace hook, so an agent that loads a global hook and another copy for itself, such as a plugin installed later or managed hooks, runs both. When a global hook sees an event that a hook without `--scope user` recorded in the same store in the last 5 seconds, it drops its own copy. It matches on the provider, session ID, hook event and the tool call ID, or else the turn ID, tool name and a hash of the prompt or tool input. The store keeps only these hashes and their times, in `.recent-hook-events.json`. Agents start both copies at once, so when a hook without `--scope user` for the same agent has recorded in that store in the last hour, a global hook waits up to half a second for it. A global hook on its own never drops an event, so two identical commands in one turn are both recorded, and two hooks without `--scope user` are never deduplicated. The first events in a new trace store can still be recorded twice, and the Grok Build desktop app's Claude Code and Cursor copies record under different provider names, so they are not matched. Keep one copy to be sure.

### Code state around checks

A recorded test run shows that the tests passed, not which code they ran on. `--code-state` records that too, and `review` then [compares it with the code under review](review.md#check-which-code-the-tests-ran-on). It is off by default.

```bash
agent-strace setup --code-state                # Claude Code
agent-strace setup --cli codex --code-state    # or another agent
agent-strace setup --global --code-state       # every agent
```

The agent-trace plugins for Claude Code, Codex and Copilot CLI do not record code state. Where a Codex or Copilot CLI plugin registers the hooks, setup leaves them as they are and says it did not apply `--code-state`.

When a shell call runs a test or check that `review` recognizes, such as `pytest`, `npm test` or `ruff`, the hook before the call records `code_state` on the `tool_call`:

```json
"code_state": {
  "version": 1,
  "base": "<HEAD commit ID>",
  "tree": "<tree ID of the working files>",
  "files": [
    {"path": "src/price.py", "mode": "100644", "blob": "<blob ID>"},
    {"path": "src/old.py", "deleted": true},
    {"path": ".env.local", "omitted": "sensitive"}
  ],
  "duration_ms": 71
}
```

- `files` lists what differs from `base`, including untracked files that git does not ignore. No file content is stored. Files on the [sensitive list](commands.md#audit) have no blob ID.
- The hook after the call records the same object on its `tool_result` or `error`, so a file that changed during the run is visible. It leaves `files` out when `tree` is the same as before the call. It records nothing when the call has no `tree`.
- The first state is from before the whole shell call. For `sed -i s/1/2/ price.py && pytest`, only the second one shows the edited file.
- Git computes the IDs, so line endings and clean filters apply as they do in a commit. It uses a temporary copy of the index, with git hooks turned off. Your index, commits and files are not changed. A clean filter from your own config still runs, and can write its own files.
- On Linux and macOS, git does not outlive the hook, and the temporary copies of the index and the config are removed with it. When the agent stops the hook, that is done before the hook exits; when the agent kills it with SIGKILL, about a second later.
- Hooks run outside the agent's sandbox, and the agent can write the repository's `.git/config`. So a clean filter runs only when it is set in your global or system git config, which is where `git lfs install` puts it. When the repository's own config sets one, as `git lfs install --local`, git-crypt and `nbstripout --install` do, nothing is run and the state is `unsupported`. The config is read once, and git then runs on a temporary copy of it, so a change during the capture has no effect.
- Changes in the trace directory and in other repositories inside this one are left out.

When there is no state to record, `unavailable` holds the reason in place of `base`, `tree` and `files`:

| `unavailable` | Meaning |
|---|---|
| `timeout` | The capture took longer than 1 second. Git is stopped and the check runs as usual |
| `not_a_repository` | The check ran outside a git repository |
| `too_many_files` | More than 1,000 files differ from `base` |
| `unsupported` | The repository has no commit, has submodules, is a sparse checkout, sets `core.worktree`, has files marked assume-unchanged, or names a command in its own git config that the capture would run, such as a clean filter, or turns on a hook from your config that it would run; the index or another file that the capture copies from `.git` is not a regular file, or they are larger than 256 MB together; git is older than 2.26; the check runs in the background; its directory is missing or not certain, as in `cd $DIR && pytest`; it names a path in another repository, as in `go test -C ../other` or `env -C ../other pytest`; the same command swaps the code and back, as in `git stash && pytest && git stash pop`; or the agent is OpenCode, whose hooks can run after the check starts |
| `git_error` | Git is missing or failed |

Each check pays for two captures, so the agent waits up to about 2 seconds longer. `duration_ms` shows the time each one took.

The state stays in the local trace. It is not captured with `--metadata-only` or when `AGENT_STRACE_ENDPOINT` sends events to a collector, and `share`, HTML replays, `export --anonymize`, and OTLP and EU AI Act exports leave it out. Outputs that show the stored events include it: `export --format json`, `ndjson` and `csv`, `inspect`, and the MCP server. A blob ID is a hash of the file, so anyone who has it can check a guess at the content.

The state does not show ignored files, installed packages or the environment, or a file that changed during the run and changed back.

### Live capture verification

`agent-strace setup --cli PROVIDER --verify --live` is the supported path from
installed configuration to observed local evidence for Claude Code and Codex.
It runs the provider's static setup check first, including the resolved config
and agent-trace executable. It then selects the newest recorded session whose
hook evidence matches the requested provider. Pass `--session SESSION_ID` to
select a specific session or prefix.

The report names the session ID, provider, capture method, observed event
types, start and end markers, redaction state, evidence-health status, packaged
capture-matrix version, and every declared gap from that provider's
[capture matrix](capture-matrix.md) entry. The command exits non-zero for
missing or stale setup, no matching session, empty or unreadable evidence, a
provider mismatch, or `unknown` or `invalid` evidence health.

A pass means the selected trace contains reviewable evidence. The trace may
predate this installation. The provider's coverage and verification status
in the capture matrix stay the same.

The verifier never starts Claude Code, Codex, or a model request. Record a
small local session yourself, exit it cleanly, then run:

```bash
agent-strace setup --cli claude --verify --live
agent-strace setup --cli codex --verify --live

# Select an older or otherwise specific matching trace
agent-strace setup --cli codex --verify --live --session SESSION_ID
```

For Claude Code, accept the workspace trust prompt before the session. For
Codex, [review and enable the hooks](#trust-the-hooks-and-verify-capture) first.
Check that the selected session is the one you just finished. If the new session
recorded nothing, the most recent matching trace may be an older one.

### Claude Code hook verification

`agent-strace setup --cli claude --verify` checks the Claude Code hooks without
changing any file. It reads the user settings file:
`$CLAUDE_CONFIG_DIR/settings.json` when that variable is set in your shell,
otherwise `~/.claude/settings.json`. As in Claude Code, a set value is used as
is: `~` is not expanded, a relative path starts from the current directory, and
an empty value means the current directory. That file must be valid JSON and
contain each of the 7 generated hooks exactly once, as a `command` handler. The
`PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `SessionStart` and
`SessionEnd` hooks need a match-all matcher (`""`, `"*"` or omitted).
Unrelated hooks and extra fields such as `timeout` are allowed. Stale
agent-trace hooks, hooks under the wrong event, an `if` or `args` field on an
agent-trace hook, and mixed redaction modes fail. Any consistent redaction mode
passes, whatever flags you pass to `--verify`. The check also runs
`agent-strace --version` from `PATH` and fails if it is missing or reports
another version.

It also reads the other settings layers that can stop these hooks:

- `.claude/settings.json` and `.claude/settings.local.json` in the current
  directory. Run the check from the directory where you start Claude Code.
- Managed settings: `managed-settings.json` and the `managed-settings.d/*.json`
  drop-ins in `/Library/Application Support/ClaudeCode` (macOS),
  `/etc/claude-code` (Linux and WSL) or `C:\Program Files\ClaudeCode`
  (Windows).

The check fails when:

- `disableAllHooks` is `true` in the highest layer that sets it (managed, then
  local, then project, then user). An invalid managed value is ignored, as
  Claude Code does. In other files it must be `true` or `false`.
- `disableAllHooks` is `true` in user settings and only a project or local file
  sets it back to `false`. Other projects then run no hooks.
- Managed settings set `allowManagedHooksOnly` to anything but `false`. Claude
  Code reads an invalid value as `true`, and then runs only managed hooks.
- A settings file it reads is not valid JSON or cannot be read. A missing
  project, local or managed file is fine. Claude Code skips a managed file that
  the OS will not let it read, so the check skips it too.
- A project, local or managed file has agent-trace hooks that are not exact
  copies of the user settings hooks. Claude Code merges hooks from all layers
  and runs an identical handler once, so exact copies pass. Other copies can
  record events twice or with another redaction mode.

**A passing static check does not mean Claude Code trusted this folder, ran the
hooks or captured events.** In an interactive session, Claude Code runs no
hooks until you accept the workspace trust dialog. Run a local session, then
use `agent-strace setup --cli claude --verify --live`.

Not checked: other settings values (run `claude doctor`), the `--settings`,
`--setting-sources`, `--bare` and `--safe-mode` flags, MDM and server-managed
policy, plugin and skill hooks, and `settings.local.json` at the repository
root when you start Claude Code in a subdirectory or worktree. A
`CLAUDE_CONFIG_DIR` set only in a settings `env` block is not followed.

### OpenAI Codex hooks

**Save any custom hooks first.** `agent-strace setup --cli codex` replaces the entire `$CODEX_HOME/hooks.json` file (default `~/.codex/hooks.json`). If you use the [Codex plugin](codex-plugin.md), skip this command. Both installation methods require the following trust step.

#### Trust the hooks and verify capture

1. Run `agent-strace setup --cli codex --verify`. Compare **Configured** with **Trusted**. If all nine are configured and only five are trusted, review the four listed hooks. You can skip reinstalling them.
2. Reload Codex. In the desktop app, open **Settings > Hooks**. In the interactive CLI, run `/hooks`.
3. For user-level hooks, open **User config**. For the plugin, open its entry. Expand each hook (for example, **Hook 1**) and check **Command**. Enable only the `agent-strace hook` commands you trust. Codex tracks trust separately for each hook. `codex exec` silently skips untrusted commands.
4. Start a new session in your repository, ask Codex to list the files, then end the session. From the same directory, run `agent-strace setup --cli codex --verify --live`.

Compare `Session` with the first 16 characters of your Codex session ID. You can also run `agent-strace replay SESSION_ID` with the ID from the report to check the prompt.

Look for `Start marker: observed`, `End marker: observed` and `llm_response`. If an event is missing, check your Codex version and the corresponding hook in the Hooks view. Codex 0.143.0 ignores `SessionEnd`, and `PostModelRequest` requires Codex 0.164.0 or later.

In the app, expanding **PreToolUse** shows the command `agent-strace hook --provider codex pre-tool`. Review the other events the same way.

![Codex Settings > Hooks showing User config with Hook 1 expanded under PreToolUse and its AgentTrace command enabled](assets/codex-user-hooks.png)

#### Reading the trust check

For example, after updating a five-hook installation, you might see these lines from `--verify`.

```text
Configured: 9/9 events, redaction: default
Trusted: 5/9 confirmed and enabled in user config.
Needs review: SubagentStart, SubagentStop, SessionEnd, PostModelRequest
```

- **Configured** counts the expected event commands in the installed file. If you see `Configured: 5/9` and `Trusted: 5/5`, four hooks are missing. Follow the [upgrade steps](#upgrading-codex-hooks) to install them.
- **Trusted** counts enabled user hooks whose current declarations match saved approvals in `config.toml`. Review new or changed commands in Codex. A disabled hook stays off even if you previously trusted it.
- **Unknown** means the check could not confirm trust. Check the Hooks view directly for plugin installs, custom fields, unrecognized approval data or a Python 3.10 installation reading `config.toml`.
- **Live capture** requires a recorded session. Even with all nine approvals, an older Codex version can skip events it doesn't support. Run `--verify --live` to see what the selected session actually recorded.

#### Hook file and backup

Setup also prints the JSON shown below.

If `$CODEX_HOME/config.toml` enables the [agent-trace Codex plugin](codex-plugin.md), setup does not write `hooks.json`. The plugin already registers these hooks, and Codex would record every event twice. Setup names the plugin and prints the `codex plugin remove` command to run if you want manual hooks instead. While the plugin is enabled, setup does not apply `--redact`, `--no-redact` or `--code-state` to Codex and says so, as in `Did not apply --code-state to Codex. The plugin hooks do not record code state.` To use one of these flags, remove the plugin first. `--cli all` does the same. See [Duplicate hook avoidance](codex-plugin.md#duplicate-hook-avoidance).

As in Codex, a set `CODEX_HOME` must name an existing directory, and `~` in its value is not expanded. Otherwise setup fails and writes nothing. Setup creates `~/.codex` when it is missing. Codex does not read `CODEX_CONFIG_DIR`, so setup ignores it and prints a note when it names another directory. Older agent-strace versions wrote `hooks.json` there, where Codex never loads it. You can delete that stale file.

Before replacing an existing file, setup copies its original bytes once to `hooks.json.agent-strace.bak` in the same directory. Repeated setup runs preserve that first backup. To restore the pre-agent-trace config:

```bash
cp ~/.codex/hooks.json.agent-strace.bak ~/.codex/hooks.json
```

When `CODEX_HOME` is set, use `cp "$CODEX_HOME/hooks.json.agent-strace.bak" "$CODEX_HOME/hooks.json"` instead. If no config existed before setup, no backup is created; remove the generated `hooks.json` from that directory. **Setup replaces the entire hooks file**; if you added other tools after a prior backup, inspect and merge hooks manually instead of blindly re-running setup.


```json
{
  "hooks": {
    "SessionStart": [{ "matcher": "startup|resume|clear|compact", "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex session-start" }] }],
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex user-prompt" }] }],
    "PreToolUse": [{ "matcher": ".*", "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex pre-tool" }] }],
    "PostToolUse": [{ "matcher": ".*", "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex post-tool" }] }],
    "Stop": [{ "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex stop" }] }],
    "SubagentStart": [{ "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex subagent-start" }] }],
    "SubagentStop": [{ "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex subagent-stop" }] }],
    "SessionEnd": [{ "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex session-end", "timeout": 3 }] }],
    "PostModelRequest": [{ "hooks": [{ "type": "command", "command": "agent-strace hook --provider codex post-model-request" }] }]
  }
}
```

Codex sends one JSON object to each command hook on stdin. agent-strace records the common Codex fields (`session_id`, `turn_id`, `tool_use_id`, `tool_name`, `tool_input`, `tool_response`, `prompt`, `last_assistant_message`, and for subagent hooks `agent_id` and `agent_type`) into the same `.agent-traces/` session store used by Claude Code. `SessionEnd` records a `session_end` event; its `timeout` of 3 seconds is the most Codex allows for that hook. A Codex subagent is not a separate session: `SubagentStart` and `SubagentStop` are recorded as `subagent_start` and `subagent_stop` events in the parent's trace, and the subagent's tool calls are recorded there too. `PostModelRequest` records one `llm_response` event per model request with the `model`, `status`, `error`, `turn_id` and `token_usage` Codex sends, attributed to the subagent when it made the request. Codex `0.164.0` and later fire it; older releases ignore it. See the [capture matrix](capture-matrix.md#openai-codex) for details and token semantics.

#### Upgrading Codex hooks

Upgrading the CLI leaves your installed hooks in place.

- **User-level hooks.** Run `agent-strace setup --cli codex --verify`. Older installs may lack `SessionEnd`, `SubagentStart`, `SubagentStop` or `PostModelRequest`. If hooks are missing, save any custom hooks and rerun `agent-strace setup --cli codex` with your original flags, including `--global` if used. Restore any custom entries. Setup lists new or changed commands that need trust. Unchanged commands keep their trust.
- **Plugin.** [Update the plugin](codex-plugin.md#update) and review all its hooks again.

[Trust the hooks and verify capture](#trust-the-hooks-and-verify-capture) in a new session.

#### Troubleshooting

If Codex does not list the hooks after you create the file:

- Use the root `$CODEX_HOME/hooks.json` file (default `~/.codex/hooks.json`) for user-level hooks, or `<repo>/.codex/hooks.json` for project-level hooks. `$CODEX_HOME/hooks/hooks.json` is for plugin-bundled hooks and is not the normal user config path.
- Run setup with the same `CODEX_HOME` that Codex sees. Setup resolves the directory from its own environment.
- Check `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`) and remove `[features].hooks = false` (or the legacy `[features].codex_hooks = false`) if present. Hooks are enabled by default unless a user, system, or admin config layer disables them.
- Reload Codex or refresh the Hooks view, then [review and enable the hooks](#trust-the-hooks-and-verify-capture).

To diagnose the installed **Codex user-level** configuration without changing
files, run `agent-strace setup --cli codex --verify`. It checks that
`hooks.json` in the directory Codex reads (`$CODEX_HOME`, or `~/.codex` when
`CODEX_HOME` is unset or empty) is valid and
contains the generated commands expected by this agent-trace version. Unrelated
user hooks are allowed. A malformed command in the same file can prevent
Codex from loading **all** hooks. If verification names an invalid field,
fix that entry before checking trust. It also verifies that `agent-strace` is on `PATH`
and that its `--version` output matches this installation, and returns non-zero
for missing/stale config, hooks disabled in `config.toml`, a set `CODEX_HOME`
that is not an existing directory, missing executable or version mismatch.
Like setup, it ignores `CODEX_CONFIG_DIR` and prints a note when it names
another directory. A Codex project-specific hooks file is **not** checked by
this command.

When `config.toml` enables the agent-trace Codex plugin, the check reads the
plugin's hooks file instead of `hooks.json`, and its output names the plugin
and that file. If `hooks.json` also has agent-trace hooks, the check warns that
Codex records every event twice and prints how to remove one copy. The warning
alone does not fail the check. See [Verify](codex-plugin.md#verify) in the
plugin guide.

The check also reads `config.toml` from the same directory and fails when its
top-level `[features]` table sets `hooks = false` (including the dotted form
`features.hooks = false`). The legacy key `codex_hooks` counts too; when both
keys are set, `hooks` wins, as in Codex. A missing `config.toml` or an unset
key passes because Codex enables hooks by default. Invalid TOML, or a
non-boolean value for either key, fails with a diagnostic naming the file,
because Codex rejects such a config. Codex profiles
(`[profiles.<name>.features]`), `-c` overrides, and project, system, or managed
config layers are **not** checked. On Python 3.10, which has no `tomllib`, a
minimal built-in reader looks only for these keys and does not validate the
rest of the file.

**The [trust check](#reading-the-trust-check) is advisory.** Missing approvals,
disabled individual hooks and unknown trust leave the static check's exit
code unchanged. Verification runs only the local `agent-strace --version`
probe. It never starts Codex, executes a hook, grants trust or writes config.
[Verify capture](#trust-the-hooks-and-verify-capture) in a new session.

A successful verification prints the installed hooks path (and, for the
plugin, its name and directory), matching event count,
actual redaction mode, the `config.toml` path and hooks feature state, and
resolved executable path and version. It accepts
consistent default, `--redact` and `--no-redact` installations regardless
of flags passed to `--verify`. On mismatches, inspect and edit the reported
hook entry; re-running setup can overwrite non-agent-trace user hooks.

### Gemini CLI hooks

`agent-strace setup --cli gemini` writes a Gemini CLI extension to the user extensions directory that Gemini CLI loads:

```
~/.gemini/extensions/agent-strace/
├── gemini-extension.json
└── hooks/
    └── hooks.json
```

The manifest also registers the [MCP server](mcp.md) (`agent-strace mcp`), started in the workspace. It declares one extension setting, `AGENT_TRACE_DIR`. Gemini CLI passes the value to the hooks and the MCP server, so both use the same trace store. Leave it empty to use `.agent-traces/` in the workspace. Change it with `gemini extensions config agent-strace`, or export `AGENT_TRACE_DIR` before starting Gemini CLI.

When `GEMINI_CLI_HOME` is set and not empty, setup writes to `$GEMINI_CLI_HOME/.gemini/extensions/agent-strace` instead, as Gemini CLI does. The value is used as is: `~` is not expanded, and a relative value starts from the current directory. Run setup with the same `GEMINI_CLI_HOME` that Gemini CLI sees, and prefer an absolute path: a relative one only matches when both start in the same directory. Setup creates missing directories, as Gemini CLI does, and prints the paths it wrote.

Gemini CLI does not read `GEMINI_CONFIG_DIR`, so setup ignores it and prints a note when it names a different directory. In that case an older agent-strace version may have installed the extension under `$GEMINI_CONFIG_DIR/extensions/agent-strace`, which Gemini CLI does not load. You can delete that copy.

The generated `hooks.json` registers `SessionStart`, `BeforeAgent`, `BeforeTool`, `AfterTool`, `AfterAgent`, and `SessionEnd` command hooks:

```json
{
  "hooks": {
    "SessionStart": [{ "matcher": "*", "hooks": [{ "name": "agent-strace-session-start", "type": "command", "command": "agent-strace hook --provider gemini session-start", "timeout": 5000 }] }],
    "BeforeAgent": [{ "matcher": "*", "hooks": [{ "name": "agent-strace-user-prompt", "type": "command", "command": "agent-strace hook --provider gemini user-prompt", "timeout": 5000 }] }],
    "BeforeTool": [{ "matcher": "*", "hooks": [{ "name": "agent-strace-tool-call", "type": "command", "command": "agent-strace hook --provider gemini pre-tool", "timeout": 5000 }] }],
    "AfterTool": [{ "matcher": "*", "hooks": [{ "name": "agent-strace-tool-result", "type": "command", "command": "agent-strace hook --provider gemini post-tool", "timeout": 5000 }] }],
    "AfterAgent": [{ "matcher": "*", "hooks": [{ "name": "agent-strace-assistant-response", "type": "command", "command": "agent-strace hook --provider gemini stop", "timeout": 5000 }] }],
    "SessionEnd": [{ "matcher": "*", "hooks": [{ "name": "agent-strace-session-end", "type": "command", "command": "agent-strace hook --provider gemini session-end", "timeout": 5000 }] }]
  }
}
```

Gemini sends one JSON object to each command hook on stdin. agent-strace records `session_id`, `tool_name`, `tool_input`, `tool_response`, `prompt`, and `prompt_response` into the same `.agent-traces/` session store used by Claude Code and Codex.

### Cursor hooks

Cursor is now [Grok Build](https://docs.grok.com/build/). The Grok Build desktop app (the former Cursor app, with its editor and Agents Window) reads `.cursor/hooks.json` and `~/.cursor/hooks.json`, so `setup --cli cursor` covers it. The `grok` terminal UI needs the Claude Code hooks instead; see [Grok Build terminal UI](#grok-build-terminal-ui). The `cursor` CLI value and the `cursor-agent` session label are unchanged, so existing configs and traces keep working.

`agent-strace setup --cli cursor` writes a project-local Cursor hooks file:

```
.cursor/
└── hooks.json
```

When `.cursor/hooks.json` already exists, `setup --cli cursor` and `--cli all` merge into it, as `setup --global` does with `~/.cursor/hooks.json`. They keep its other keys and every hook that does not run `agent-strace hook`, and replace the agent-strace hooks already there. Before the first change, setup copies the file to `.cursor/hooks.json.agent-strace.bak` and prints `Backed up the existing Cursor (Grok Build) hooks file: PATH`. Later runs keep that copy, so it holds the file as it was before the first setup run that changed it. Restore it with `cp .cursor/hooks.json.agent-strace.bak .cursor/hooks.json`, in `$CURSOR_CONFIG_DIR` when that is set. A file that is not valid JSON, or whose `hooks` value has the wrong shape, stops setup with exit 1, and nothing is written for any agent. Earlier versions replaced the whole file with no backup.

Set `CURSOR_CONFIG_DIR` to write the file somewhere else. The generated config registers Cursor-native prompt, shell, file-edit, assistant-response, session-start, and session-end command hooks:

```json
{
  "version": 1,
  "hooks": {
    "sessionStart": [{ "type": "command", "command": "agent-strace hook --provider cursor session-start" }],
    "beforeSubmitPrompt": [{ "type": "command", "command": "agent-strace hook --provider cursor before-submit-prompt" }],
    "beforeShellExecution": [{ "type": "command", "command": "agent-strace hook --provider cursor before-shell-execution" }],
    "afterShellExecution": [{ "type": "command", "command": "agent-strace hook --provider cursor after-shell-execution" }],
    "afterFileEdit": [{ "type": "command", "command": "agent-strace hook --provider cursor after-file-edit" }],
    "afterAgentResponse": [{ "type": "command", "command": "agent-strace hook --provider cursor after-agent-response" }],
    "stop": [{ "type": "command", "command": "agent-strace hook --provider cursor stop" }],
    "sessionEnd": [{ "type": "command", "command": "agent-strace hook --provider cursor session-end" }]
  }
}
```

Cursor hook coverage depends on the events Cursor emits. Native hooks capture prompts, shell commands, file edits, stop markers, and agent responses when available. MCP server tool calls are still captured most reliably through the MCP proxy configuration below. `setup --cli cursor` (and `--cli all`) prints this note; other providers do not.

#### Where Cursor traces go

The Grok Build desktop app sends the open folders with every hook, so agent-strace writes to `.agent-traces` in the open folder, whichever hooks file ran it and whichever directory a shell command ran in. In a workspace with several folders, that is the folder holding the project hooks file, or the first folder for `~/.cursor/hooks.json`. `AGENT_TRACE_DIR` still overrides it. Earlier versions wrote what `~/.cursor/hooks.json` recorded to `~/.cursor/.agent-traces`, and a shell command run in a subdirectory to that subdirectory's `.agent-traces`. Read those with `AGENT_TRACE_DIR=~/.cursor/.agent-traces agent-strace list`.

The app runs `~/.cursor/hooks.json` and, in a trusted workspace, `.cursor/hooks.json` side by side, without merging identical entries, so with agent-strace hooks in both, every hook fires twice. When every agent-strace hook in the project file is also in the user file, the project copy does nothing and the session is recorded once. When the project file has hooks of its own, such as the user file without `--redact` and the project file with it, both copies record: the project copy in the workspace, the user copy in `~/.cursor/.agent-traces`. agent-strace compares the two files only when it reads the user file the way the app does: plain JSON without comments, passing the app's checks, with matchers made only of letters, digits, spaces and `_ | . * ^ $ : / -`. Otherwise both copies record. To be sure of one copy, keep the agent-strace hooks in one file.

This was checked against the hook runtime in Cursor 3.15.6, not against a signed-in session.

#### Grok Build terminal UI

The `grok` terminal UI skips the hooks `setup --cli cursor` writes unless you set `cursor_hook_entries = true` under `[features]` in `~/.grok/config.toml` (or `GROK_CURSOR_HOOK_ENTRIES=1`). Even then it skips `afterShellExecution` and `afterFileEdit`, so the trace gets shell commands but no command output or file edits.

`grok` runs Claude Code hooks by default, so record its sessions with those: add the hooks `agent-strace setup --cli claude` prints to `~/.claude/settings.json`. Sessions are recorded as `claude-code`, with Grok's tool names such as `run_terminal_command` and `search_replace`. An interactive session runs your hooks only after you trust the folder; `grok -p` runs them without that. Project hooks, such as `.claude/settings.json`, always need `/hooks-trust` or `--trust`, and never load when `grok` starts in your home directory, `/tmp`, or a filesystem root ([hooks](https://docs.grok.com/build/features/hooks)).

#### Recording one session twice

The Grok Build desktop app also runs Claude Code hooks from `.claude/settings.local.json`, `.claude/settings.json` and `~/.claude/settings.json`, by default ([third-party hooks](https://docs.grok.com/build/agents-window/reference/third-party-hooks)). It runs both hook sets, so with `setup --cli cursor` and `setup --cli claude` hooks installed, each app session is recorded twice, as `cursor-agent` and as `claude-code`. `setup --cli cursor`, `setup --cli claude` (also with `--verify`) and `setup --cli all` warn when they find both.

To keep one copy, turn off Settings > Agents > Third-Party Imports > Include Third-Party Plugins, Skills, and Other Configs in the app. This also turns off its other Claude imports, such as skills and plugins. The `grok` terminal UI records once, as `claude-code`, unless you turn on `cursor_hook_entries`. Claude Code does not read `.cursor/hooks.json`, so its own sessions are recorded once either way.

This section was checked against `grok` 2.0.21 (`grok inspect`, its bundled hooks guide, and simulated hook payloads) and the hook loader in Cursor 3.15.6, not against a signed-in session.

### GitHub Copilot CLI hooks

The recommended setup is the Copilot CLI plugin, which bundles the hooks plus a trace analyst agent and skill:

```bash
copilot plugin marketplace add Siddhant-K-code/agent-trace
copilot plugin install agent-strace@agent-trace
```

See [Copilot CLI plugin](copilot-plugin.md) for verification and usage. Alternatively, `agent-strace setup --cli copilot` writes only the user-level Copilot hooks:

```
~/.copilot/
└── hooks/
    └── agent-strace.json
```

Use one of the two. If the plugin is installed and enabled under `$COPILOT_HOME/installed-plugins` or `~/.copilot/installed-plugins`, `agent-strace setup --cli copilot` (and `--cli all`) does not write `hooks/agent-strace.json`, because Copilot CLI would run both and record every event twice. It prints the plugin path and, if `hooks/agent-strace.json` already exists, the command to remove it. To switch to user-level hooks, run `copilot plugin uninstall agent-strace`, then run `agent-strace setup --cli copilot` again. While the plugin is installed, setup does not apply `--redact`, `--no-redact` or `--code-state` to Copilot CLI and says so. The plugin hooks record no code state. To use one of these flags, uninstall the plugin first.

Set `COPILOT_HOME` to install into a different Copilot config directory. The generated config registers Copilot lifecycle hooks using the native event names:

```json
{
  "version": 1,
  "hooks": {
    "sessionStart": [{ "type": "command", "command": "agent-strace hook --provider copilot session-start", "timeoutSec": 10 }],
    "userPromptSubmitted": [{ "type": "command", "command": "agent-strace hook --provider copilot user-prompt", "timeoutSec": 10 }],
    "preToolUse": [{ "type": "command", "command": "agent-strace hook --provider copilot pre-tool", "timeoutSec": 10 }],
    "postToolUse": [{ "type": "command", "command": "agent-strace hook --provider copilot post-tool", "timeoutSec": 10 }],
    "postToolUseFailure": [{ "type": "command", "command": "agent-strace hook --provider copilot post-tool-failure", "timeoutSec": 10 }],
    "agentStop": [{ "type": "command", "command": "agent-strace hook --provider copilot stop", "timeoutSec": 10 }],
    "subagentStart": [{ "type": "command", "command": "agent-strace hook --provider copilot subagent-start", "timeoutSec": 10 }],
    "subagentStop": [{ "type": "command", "command": "agent-strace hook --provider copilot subagent-stop", "timeoutSec": 10 }],
    "sessionEnd": [{ "type": "command", "command": "agent-strace hook --provider copilot session-end", "timeoutSec": 10 }]
  }
}
```

Copilot sends hook payloads on stdin. agent-strace records session starts, user prompts, hook-visible tool calls/results, failed tools, stop markers, subagent starts and stops, and session ends. Copilot's stop hook provides `transcriptPath` and `stopReason` but no response text, so assistant responses are not captured.

Copilot can fire the first `userPromptSubmitted` before `sessionStart`. A subagent started with the `task` tool is recorded as its own session with no start and no end; the parent's `subagentStart` and `subagentStop` hooks link it to the parent, so `agent-strace tree` shows it. If you set up Copilot hooks before this release, re-run `agent-strace setup --cli copilot` (or update the plugin) to register the subagent hooks; sessions captured earlier stay unlinked. See the [capture matrix](capture-matrix.md#github-copilot-cli) for the verified Copilot CLI version and known gaps.

For a machine-wide install through Copilot CLI policy hooks, see [Platform-team install](platform-install.md).

#### Copilot cloud agent

Copilot cloud agent does not run user-level hooks or plugins. `agent-strace setup --cli copilot-cloud` writes `.github/hooks/agent-strace.json` and `.github/hooks/agent-strace-cloud.sh` at the repository root. Merge them to the default branch, then set the `AGENT_STRACE_ENDPOINT` and `AGENT_STRACE_AUTH_KEY` Agents secrets for an [`agent-strace server`](server.md) collector that the cloud agent firewall allows. Without a collector, events are lost when the sandbox ends. Coverage is partial and not verified in a live job; see [Copilot cloud agent capture](copilot-cloud-agent.md).

### OpenCode

OpenCode has no command hooks; it loads plugins from its config folder. `agent-strace setup --cli opencode` writes a plugin to `~/.config/opencode/plugins/agent-trace.js` (under `$OPENCODE_CONFIG_DIR` or `$XDG_CONFIG_HOME/opencode` when set). Restart OpenCode to load it.

```bash
agent-strace setup --cli opencode
```

The plugin:

- Sends each session's prompts, tool calls, tool results, failed tools and final reply to `agent-strace hook --provider opencode`. Traces go to `.agent-traces/` in the session's directory and are labelled `opencode`.
- Sends each model step's model, token counts and the cost OpenCode recorded, so `cost`, `review` and the evidence packet can price the session instead of reporting the cost as not captured. See [model steps](capture-matrix.md#opencode).
- Records each run (the agent's work on one prompt, or on a background subagent's result) as a session start and end pair. An OpenCode session never ends, so this is what lets `health` tell a finished session from a running one. The next run resumes the same trace.
- Records a subagent's child session on its own and links it to the parent session, so `tree` and `replay --expand-subagents` show it under the parent.
- Adds the `/trace-review` command and an `agent_trace_review` tool, which run `agent-strace review` on the current branch before a pull request.
- Records only sessions in a git repository, because `review` matches sessions to branches. Set `AGENT_STRACE_OPENCODE_SCOPE=all` in OpenCode's environment to record every session.

**Background shells.** After upgrading, run `agent-strace setup --cli opencode`
again and restart OpenCode. For clients that supply a shell ID on launch and
terminal `session.synthetic` metadata, the plugin keeps the original
`tool_result` and records a separate `shell_completion`. Only lifecycle fields
and a session-scoped reference are added. No command output is copied from
the notice. If a notice arrives after the run closes, the plugin holds it in
memory until the next run of that session. Closing the plugin first can lose
that notice. Missing or conflicting references leave the outcome unknown.
Older traces cannot recover a missing completion.

In `agent-strace review SESSION_ID --format json`, open the validation
finding's `facts.background_shells`. Recognized checks also carry
`runs[].background_shell`. Compare the completion time with the merge
time and check the recorded state and exit code. A launch alone cannot
prove a pass. A zero exit alone cannot identify the tested revision.

The plugin runs `AGENT_STRACE_BIN` when set, else the `agent-strace` setup found on `PATH`, else `~/.local/bin/agent-strace`, else `agent-strace`. Re-run setup after upgrading agent-strace, or to change `--redact`/`--no-redact`. Setup replaces a plugin it wrote, and backs up a different `agent-trace.js` once as `agent-trace.js.agent-strace.bak`.

Setup also prints an `opencode.json` entry that adds [`agent-strace mcp`](mcp.md), so you can ask about traces from OpenCode chat. It does not edit `opencode.json`.

To turn the plugin off without deleting it, add `"-agent-trace"` to `"plugins"` in `opencode.json`. To remove it, delete the file. Coverage is unverified; see the [capture matrix](capture-matrix.md#opencode).

Stop and session-end coverage is provider-defined. agent-strace records these hooks when the agent CLI emits them, including empty stop payloads, but it cannot force an agent to emit a stop hook for every UI action such as deleting a conversation or interrupting a run.

### Import existing sessions

Already ran sessions without hooks? Import from Claude Code's native JSONL logs:

```bash
# Discover available sessions
agent-strace import --discover

# Import a specific session
agent-strace import ~/.claude/projects/<project>/<session-id>.jsonl
```

---

## Option 2: MCP proxy (any MCP client)

Wraps any MCP server. Works with Cursor (now Grok Build), Windsurf, or any MCP client that uses stdio transport.

```bash
# Wrap any MCP server
agent-strace record -- npx -y @modelcontextprotocol/server-filesystem /tmp
agent-strace replay
```

### GitHub Copilot Desktop

GitHub Copilot Desktop can connect to local MCP servers, but it does not expose the same hook system as Copilot CLI. For Copilot Desktop, agent-strace traces the MCP traffic that passes through a wrapped MCP server. It does not capture the full Copilot chat transcript, internal planning, token usage, or non-MCP file edits.

Use one shared trace directory so all wrapped MCP servers write to the same store:

```bash
mkdir -p ~/.agent-strace/traces
which agent-strace
```

Desktop apps often do not inherit the same shell `PATH` as your terminal. If `which agent-strace` prints `/Users/alice/.local/bin/agent-strace`, use that full path in Copilot Desktop.

Add an unwrapped reader server if you want Copilot to query existing traces:

| Field | Value |
|---|---|
| Server name | `agent-trace` |
| Type | `Local` |
| Command | `/Users/alice/.local/bin/agent-strace` |
| Arguments | `--trace-dir /Users/alice/.agent-strace/traces mcp` |

This server only exposes tools such as `list_sessions`, `get_session`, `search_events`, `get_session_summary`, and `diff_sessions`. It does not record Copilot Desktop activity by itself.

Wrap each MCP server whose tool traffic you want to record. For example, to trace the filesystem MCP server:

| Field | Value |
|---|---|
| Server name | `filesystem-traced` |
| Type | `Local` |
| Command | `/Users/alice/.local/bin/agent-strace` |
| Arguments | `--trace-dir /Users/alice/.agent-strace/traces record --name copilot-filesystem -- npx -y @modelcontextprotocol/server-filesystem /Users/alice` |

Disable any unwrapped duplicate filesystem MCP server, otherwise Copilot may call the unwrapped server and bypass the recorder.

Ask Copilot Desktop to use the traced server:

```text
Use the filesystem-traced MCP server to list files in /Users/alice/Desktop.
```

Then inspect the captured session:

```bash
TRACE=/Users/alice/.agent-strace/traces

agent-strace --trace-dir "$TRACE" list
grep -Rl '"event_type":"tool_call"' "$TRACE"/*/events.ndjson
agent-strace --trace-dir "$TRACE" replay <session-id>
agent-strace --trace-dir "$TRACE" inspect <session-id>
```

Long-lived MCP servers may keep `meta.json` counters stale while Copilot Desktop is still running. If `agent-strace list` shows `Tool calls: 0` but `replay` or `inspect` shows `tool_call` and `tool_result` events, the capture is working and the summary metadata has not been finalized yet.

### Cursor

Edit `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (per-project). The Grok Build terminal UI also reads `.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "agent-strace",
      "args": ["record", "--name", "filesystem", "--", "npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
    }
  }
}
```

### Windsurf

Edit `~/.codeium/windsurf/mcp_config.json`:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "agent-strace",
      "args": ["record", "--name", "filesystem", "--", "npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
    }
  }
}
```

### Any MCP client (general pattern)

1. Replace the server `command` with `agent-strace`
2. Prepend `record --name <label> --` to the original args
3. Use the tool normally
4. Run `agent-strace replay` to see what happened

### HTTP/SSE proxy

For MCP servers that use HTTP transport:

```bash
agent-strace record-http --url https://mcp.example.com/mcp --port 3100
# Your agent connects to http://127.0.0.1:3100
```

---

## Option 3: Python decorator

Wraps your tool functions directly. No MCP required.

```python
from agent_trace import trace_tool, trace_llm_call, start_session, end_session, log_decision

start_session(name="my-agent")  # use redact=False only for trusted local traces

@trace_tool
def search_codebase(query: str) -> str:
    return search(query)

@trace_llm_call
def call_llm(messages: list, model: str = "claude-4") -> str:
    return client.chat(messages=messages, model=model)

log_decision(
    choice="read_file_first",
    reason="Need to understand current implementation before making changes",
    alternatives=["read_file_first", "search_codebase", "write_fix_directly"],
)

search_codebase("authenticate")
call_llm([{"role": "user", "content": "Fix the bug"}])

meta = end_session()
print(f"Replay with: agent-strace replay {meta.session_id}")
```

`start_session()` writes to `$AGENT_TRACE_DIR` when it is set and non-empty, else `.agent-traces`, so the CLI reads the same store. An explicit `start_session(trace_dir=...)` wins.

`@trace_tool` and `@trace_llm_call` also work on `async def` functions. The decorated function stays a coroutine function. The result, error and duration are recorded when the call is awaited, not when the coroutine is created.

```python
@trace_tool
async def fetch(url: str) -> str:
    async with session.get(url) as resp:
        return await resp.text()
```

A failure to record never reaches the caller. The call still runs and returns its result or raises its own exception. Nothing more is recorded for a call whose call event was not written. Each argument is stored as its repr, including a default the call leaves out. When the function has no signature that can be read, as for a builtin such as `max`, or the call's arguments do not fit its signature, they are stored as `args` and `kwargs`. Keywords collected by `**kwargs` are stored as an object, so a key-named one such as `password` is redacted. A dict passed as one argument is stored as its repr, so its keys are not matched. `@trace_llm_call` records the length of a `messages` list and the `model`, each from the parameter of that name or else from a keyword collected by `**kwargs`. A call that does not fit the signature is read from its keyword arguments only. A `model`, `choice`, `reason` or alternative that is not JSON is stored as its repr.

Sessions are per thread and do not nest. Calling `start_session()` while the thread already has an active session ends that session first, exactly as `end_session()` would, then starts the new one. If ending it fails, the new session still starts. When `start_session()` or `end_session()` raises, the thread has no active session. Concurrent asyncio tasks on one event loop run on one thread, so they share its active session.

---

## Upgrade, move or remove

### Upgrade

```bash
agent-strace update           # show what changed, then upgrade
agent-strace update --check   # report only; exits 1 when a newer release exists
```

`update` upgrades with uv, pipx or pip, whichever installed agent-strace. Interactive commands also end with one line on stderr when a newer release is out. Turn that notice off with `agent-strace update --disable-check` or `AGENT_STRACE_NO_UPDATE_CHECK=1`. See [`update`](commands.md#update) and [New version notice](commands.md#new-version-notice).

The hooks run `agent-strace` from `PATH`, so most of them use the new version at once. These need one more step:

| Install | After upgrading |
|---|---|
| Codex hooks | Run `agent-strace setup --cli codex --verify`, [add any missing hooks](#upgrading-codex-hooks), then trust new or changed commands |
| Copilot CLI hooks | Re-run `agent-strace setup --cli copilot` if your hooks file has no `subagentStart` and `subagentStop` |
| OpenCode plugin | Re-run `agent-strace setup --cli opencode` and restart OpenCode. The plugin is a copy of the one this version ships |
| A plugin | Update the [Claude Code](claude-code-plugin.md#update) or [Codex](codex-plugin.md#update) plugin, or the Copilot CLI plugin |
| `setup --managed` | Install the new version at the same path, then run `setup --managed --verify` for each agent |

Then record a short session and run `agent-strace health`, or `setup --cli claude|codex --verify --live`.

### Move to another machine

- Install agent-strace and run `setup` for each agent again. Hooks, plugins and Codex hook approvals belong to one machine.
- Traces stay in each repository's `.agent-traces/`, which git ignores, so a new clone has none. Copy the directories you need, or [push](#upload-sessions-across-repositories) them to a collector first.
- Copy `~/.config/agent-trace/settings.json` if it turns [global hooks off](#turning-global-hooks-off) for some repositories or folders. `setup --disable-here` is in each clone's git config and does not move.
- Sign the new machine in with `agent-strace login`. On the old machine, `agent-strace logout` removes its key, and the collector accepts that key until it is revoked there. See [`logout`](commands.md#logout).

### Remove the hooks

Uninstalling agent-strace leaves the hooks in place, and each hook then fails because it cannot run `agent-strace`. Copilot CLI denies a tool call whose `preToolUse` hook fails (see [Platform-team install](platform-install.md#github-copilot-cli-policy-hooks)). Remove the hooks first:

| Installed with | Remove |
|---|---|
| `agent-strace setup` (Claude Code) | Delete the `agent-strace hook` entries from `~/.claude/settings.json`. After `--global`, `settings.json.agent-strace.bak` holds the file from before the first change |
| Claude Code plugin | `claude plugin uninstall agent-strace@agent-trace --scope user`. See [Uninstall](claude-code-plugin.md#uninstall) |
| `setup --cli codex` | Restore `hooks.json.agent-strace.bak`, or delete `hooks.json` when setup made no backup. See [Hook file and backup](#hook-file-and-backup) |
| Codex plugin | `codex plugin remove agent-strace@agent-trace`. See [Uninstall](codex-plugin.md#uninstall) |
| `setup --cli gemini` | Delete `~/.gemini/extensions/agent-strace` |
| `setup --cli cursor` | Delete the `agent-strace hook` entries from `.cursor/hooks.json`, and from `~/.cursor/hooks.json` after `--global` |
| `setup --cli copilot` | `rm ~/.copilot/hooks/agent-strace.json` |
| Copilot CLI plugin | `copilot plugin uninstall agent-strace` |
| `setup --cli copilot-cloud` | Delete `.github/hooks/agent-strace.json` and `.github/hooks/agent-strace-cloud.sh` from the default branch |
| `setup --cli opencode` | Delete `~/.config/opencode/plugins/agent-trace.js` |
| `setup --managed` | Delete the policy or managed settings file as root. See [Platform-team install](platform-install.md#3-install-the-file-as-root) |

Use the directory the agent reads when `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `GEMINI_CLI_HOME`, `CURSOR_CONFIG_DIR`, `COPILOT_HOME` or `OPENCODE_CONFIG_DIR` is set. To stop global hooks in one repository only, run `agent-strace setup --disable-here` there. Removing the hooks keeps the recorded sessions; delete `.agent-traces/` to remove them too.

---

## Security-sensitive repos

For repos that handle secrets, attestation logic, or cryptographic material:

```bash
cd your-sensitive-repo
agent-strace setup
```

Secret redaction is enabled by default for all capture paths. It redacts API keys, tokens, credentials, private keys, basic-auth URLs, and connection strings before they hit disk. It finds provider tokens by their documented prefixes (OpenAI, Anthropic, GitHub, GitLab, AWS access key IDs, Slack, Stripe, Google and others), JWTs and Bearer tokens, sensitive URL parameters, `-H` header values and `NAME=value` assignments, lowercase hex strings of 40 or more characters, and any value under keys like `password`, `secret`, `token`, `api_key`, or `authorization`. The patterns are heuristic and miss some shapes: an AWS secret key written as `aws_secret_access_key = ...` in an INI credentials file, with spaces around `=`, is kept. [Secret redaction](security.md#secret-redaction) lists every pattern and what it does not match.

See [security.md](security.md) for the full security guide.
