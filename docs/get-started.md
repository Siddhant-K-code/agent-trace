# Get started

Record one coding agent session, then see what it did. This takes about five minutes.

You need Python 3.10 or later. agent-trace has no runtime dependencies, and traces stay on your machine in `.agent-traces/`.

## 1. Install the CLI

=== "uv (recommended)"

    ```bash
    uv tool install agent-strace
    ```

    No uv yet? See the [uv install guide](https://docs.astral.sh/uv/getting-started/installation/).

=== "pipx"

    ```bash
    pipx install agent-strace
    ```

=== "pip"

    ```bash
    python -m pip install --user agent-strace
    ```

Check that it is on your `PATH`:

```bash
agent-strace --version
```

!!! tip "Command not found?"
    Run `uv tool update-shell` (or `pipx ensurepath`), then open a new terminal. The agent's hooks call `agent-strace` from `PATH`, so this step matters.

!!! note "The package and command are `agent-strace`"
    The project is agent-trace. The package on PyPI and the command you run are both `agent-strace`.

## 2. Connect your agent

Pick your agent. Each one gets hooks that record its session events.

=== "GitHub Copilot CLI"

    ```bash
    agent-strace setup --cli copilot
    ```

    This writes `~/.copilot/hooks/agent-strace.json`. To use the [Copilot CLI plugin](copilot-plugin.md) instead:

    ```bash
    copilot plugin marketplace add Siddhant-K-code/agent-trace
    copilot plugin install agent-strace@agent-trace
    ```

=== "Claude Code"

    Install the [plugin](claude-code-plugin.md):

    ```bash
    claude plugin marketplace add Siddhant-K-code/agent-trace
    claude plugin install agent-strace@agent-trace
    ```

    Or run `agent-strace setup` and merge the hooks it prints into `~/.claude/settings.json`. Use the plugin or the hooks, not both.

=== "OpenAI Codex"

    Install the [plugin](codex-plugin.md):

    ```bash
    codex plugin marketplace add Siddhant-K-code/agent-trace
    codex plugin add agent-strace@agent-trace
    ```

    Alternatively, install [user-level hooks](setup.md#openai-codex-hooks) with `agent-strace setup --cli codex`. This replaces `hooks.json`, so save any custom hooks first. Choose one installation method.

    !!! warning "Enable the hooks before your first session"
        Reload Codex. Open **Settings > Hooks** in the app or `/hooks` in the terminal. Review and trust the `agent-strace` commands. `codex exec` silently skips untrusted hooks. [Check setup and capture](setup.md#trust-the-hooks-and-verify-capture).

=== "Gemini CLI"

    ```bash
    agent-strace setup --cli gemini
    ```

=== "Cursor (Grok Build)"

    Run this in your project. The Grok Build desktop app reads the file it writes, `.cursor/hooks.json`. The `grok` terminal UI skips it by default, so for `grok` add the hooks `agent-strace setup --cli claude` prints to `~/.claude/settings.json` instead ([why](setup.md#grok-build-terminal-ui)):

    ```bash
    agent-strace setup --cli cursor
    ```

    An existing `.cursor/hooks.json` keeps its other hooks, and setup backs it up once as `.cursor/hooks.json.agent-strace.bak` before changing it.

=== "OpenCode"

    ```bash
    agent-strace setup --cli opencode
    ```

    This writes a plugin to `~/.config/opencode/plugins/agent-trace.js`. Restart OpenCode to load it. It records sessions in git repositories only ([OpenCode](setup.md#opencode)).

For Amp, copy the [project plugin example](amp.md#record-threads). Other agents, MCP clients and Python code: see [Setup](setup.md).

!!! note "Using Nix?"
    [agents.nix](https://github.com/sudosubin/agents.nix) packages the agent-strace skill, the Copilot CLI plugin and the Codex marketplace, pinned to each release. Add [its overlay](https://github.com/sudosubin/agents.nix#overlay), then use:

    ```nix
    pkgs.agent-skills.github.siddhant-k-code.agent-trace.agent-strace       # skill
    pkgs.agent-plugins.github.siddhant-k-code.agent-trace.agent-strace      # Copilot CLI plugin
    pkgs.codex-marketplaces.github.siddhant-k-code.agent-trace.agent-trace  # Codex marketplace
    ```

    They don't include the CLI. Install it as in step 1, because the hooks call `agent-strace` from `PATH`.

## 3. Record a session

1. Restart the agent if you haven’t already, then start a session in your repository.
2. Create a branch and ask the agent for one small change.
3. End the session so the recorder can capture its final events.

## 4. See what happened

```bash
agent-strace replay   # the latest session, in order
agent-strace health   # what the capture recorded and what it missed
agent-strace review   # findings for this branch
```

`health` shows whether capture worked. For a Claude Code session it starts like this:

```text
Evidence health: partial
Session:   11111111-2222-33
Provider:  claude (from hook events)
Finalized: yes
Events:    10
Types:     session_start 1, session_end 1, tool_call 3, tool_result 2, error 1, user_prompt 1, assistant_response 1
Redaction: on (recorded at session start)
```

Check that `Provider` names your agent, that `Finalized` is `yes` after the session ended, and that `Types` has the prompts and tool calls you expect. `partial` is normal: it exits 0, because every agent in the [capture matrix](capture-matrix.md) has known gaps. `unknown`, `invalid` or no session exits 1. If there is no session, run the commands from the directory where the agent ran, since each directory has its own `.agent-traces/`.

For Codex or Claude Code, run the matching check from the same directory and confirm it selected the session you just finished.

```bash
agent-strace setup --cli codex --verify --live
agent-strace setup --cli claude --verify --live
```

## Upgrade or remove

To upgrade, run:

```bash
agent-strace update
```

It lists what changed since your version, asks, and upgrades with uv, pipx or pip, whichever installed agent-strace. When a newer release is out, interactive commands end with one line that says so; `agent-strace update --disable-check` turns it off. See [`update`](commands.md#update).

After upgrading, [check for missing Codex hooks](setup.md#upgrading-codex-hooks), and re-run `agent-strace setup --cli opencode` if you use OpenCode. If you use the [Codex plugin](codex-plugin.md#update), update it and trust its hooks again. [Upgrade](setup.md#upgrade) lists every agent.

To remove agent-strace, first remove the plugin or the hooks that `setup` wrote ([Remove the hooks](setup.md#remove-the-hooks)), because uninstalling leaves them in place. Then uninstall the CLI:

=== "uv"

    ```bash
    uv tool uninstall agent-strace
    ```

=== "pipx"

    ```bash
    pipx uninstall agent-strace
    ```

=== "pip"

    ```bash
    python -m pip uninstall agent-strace
    ```

## Privacy

- Secret redaction is on by default.
- Traces are written to `.agent-traces/` in the session's working directory, or to `AGENT_TRACE_DIR` when it is set. They are not uploaded unless you [turn on uploads](setup.md#upload-sessions-across-repositories) or point the hooks at a collector.
- Anonymous product telemetry is on by default and never includes prompts, paths or trace contents. Turn it off with `agent-strace telemetry disable`. See [Telemetry](telemetry.md).

## Next steps

- [Review an agent pull request](ai-agent-pr-evidence.md) in CI with the GitHub Action.
- [Read the five findings](review.md#findings) that `review` reports.
- [See what each agent captures](capture-matrix.md) and its known gaps.
- [Browse every command](commands.md).
