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

Other agents, MCP clients and Python code: see [Setup](setup.md).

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

For Codex or Claude Code, run the matching check from the same directory and confirm it selected the session you just finished.

```bash
agent-strace setup --cli codex --verify --live
agent-strace setup --cli claude --verify --live
```

## Upgrade or remove

=== "uv"

    ```bash
    uv tool upgrade agent-strace
    uv tool uninstall agent-strace
    ```

=== "pipx"

    ```bash
    pipx upgrade agent-strace
    pipx uninstall agent-strace
    ```

After upgrading the CLI, [check for missing Codex hooks](setup.md#upgrading-codex-hooks). If you use the [Codex plugin](codex-plugin.md#update), update it and trust its hooks again.

Uninstalling leaves the agent's hooks in place. Remove the plugin, or the hooks file that `setup` wrote, as well.

## Privacy

- Secret redaction is on by default.
- Traces are written only to `.agent-traces/` in the session's working directory.
- Anonymous product telemetry is on by default and never includes prompts, paths or trace contents. Turn it off with `agent-strace telemetry disable`. See [Telemetry](telemetry.md).

## Next steps

- [Review an agent pull request](ai-agent-pr-evidence.md) in CI with the GitHub Action.
- [Read the five findings](review.md#findings) that `review` reports.
- [See what each agent captures](capture-matrix.md) and its known gaps.
- [Browse every command](commands.md).
