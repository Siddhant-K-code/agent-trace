# Amp

A checkout test passes. Before the push lands, someone changes the free shipping threshold in another file. Git rebases the branch cleanly. Does the earlier test still describe the commit about to ship?

The [Amp project plugin example](https://github.com/Siddhant-K-code/agent-trace/tree/main/examples/amp/agent-trace) records one Python test run and checks it against the current commit. It also [records each thread](#record-threads), so `review` can read its ordinary test runs in any language. It adds an editable reminder to [Ship](https://ampcode.com/docs/orbs/shipping#the-default-ship-flow) to compare again before each push attempt. You can also [read existing traces over MCP](#read-existing-traces-in-amp) independently.

## Install the Ship example

Use a trusted Git project where the workspace root is the Git root, the base is `origin/main`, and `python3 -m unittest discover` runs the suite in under 120 seconds. The test process runs project code with the executor's permissions. Review both files before enabling the plugin.

In the environment Amp uses for the project, install the tested package version alongside the project's test dependencies. Use Python 3.10 or newer. For an orb, install it **inside the orb** or in the project's orb setup.

```sh
python3 -m pip install 'agent-strace==0.165.0'
python3 -c 'from agent_trace import code_state, code_match'
git rev-parse --verify refs/remotes/origin/main
```

The wheel provides the Python library. Get the two plugin files from the matching AgentTrace release. From your target project's root, run these commands and review `index.ts` and `probe.py` in the downloaded directory.

```sh
version=$(python3 -c 'import agent_trace; print(agent_trace.__version__)')
checkout=$(mktemp -d)
git clone --depth 1 --branch "v$version" https://github.com/Siddhant-K-code/agent-trace.git "$checkout"
src="$checkout/examples/amp/agent-trace"
```

For a local trial, keep both files together and exclude the copy so it stays out of the push and leaves the worktree clean.

```sh
mkdir -p .amp/plugins
mkdir .amp/plugins/agent-trace &&
  cp "$src/index.ts" "$src/probe.py" .amp/plugins/agent-trace/ &&
  printf '\n/.amp/plugins/agent-trace/\n' >> "$(git rev-parse --git-path info/exclude)"
git status --short
```

For a shared installation, commit the two reviewed files instead of excluding them. A new orb needs its own copy. In Amp, run **Reload Configuration** in the command palette. Look for `agent_trace_check` in the loaded plugin's tools. In the CLI use `amp plugins list`. See [Amp plugin loading](https://ampcode.com/docs/customize/plugins#reloading-plugins).

## Try it without pushing

Start with a clean feature branch. Use this prompt in one Amp thread.

> Use agent_trace_check in test mode, then in compare mode. Report the outcome, test_base, candidate, match and action. Do not edit files, fetch, rebase or push.

You can also check the helper from a terminal. This uses a separate test thread key.

```sh
python3 .amp/plugins/agent-trace/probe.py test T-demo
python3 .amp/plugins/agent-trace/probe.py compare T-demo
```

`test` runs discovery with a fresh Python bytecode cache path. It records the working tree before and after the run, the exit code and a restricted unittest summary. If the process exits zero without a confirmed passing test, the trace stores that value as `process_returncode` so review cannot infer a pass from the exit alone.

`compare` reads the latest run for this thread without running tests. It checks the current worktree and uses the [review code comparison](review.md#check-which-code-the-tests-ran-on) for the local `origin/main..HEAD` range. The helper never fetches, rebases or pushes.

| Observation | Advice |
|---|---|
| A passing run matches the clean candidate (`exact`) | `matches` applies to this check only. A new commit message can leave the tested tree unchanged. |
| A branch file differs (`changed`) or other files differ (`surroundings_changed`) after a pass | `rerun` asks for a fresh test and comparison. Even when validation still says `present`, the new threshold can change the result. |
| The suite fails, no tests pass, the checkout is dirty or cannot be captured, or evidence is missing or incomplete | `stop`. Inspect the cause before proceeding. Treat any tool error as unknown. |

For a second check, rebase a disposable branch onto a base that changed the threshold and ask for `compare` again in the **same thread**. Expect `surroundings_changed` when the changed setting is outside the branch diff. If the next run fails on the new commit, the result can be both `exact` and `failed`.

## Record threads

The plugin sends each prompt, tool call, tool result and final reply to [`agent-strace hook --provider amp`](commands.md#hook), as the other [agent CLI hooks](integrations.md#agent-cli-hooks) do. The agent does not have to call anything. This needs `agent-strace` 0.158.0 or later. `agent-strace` must be on the executor's `PATH`, or set `AGENT_STRACE_BIN` to its path.

```sh
agent-strace list
agent-strace review SESSION_ID --commits origin/main..HEAD
```

- One thread is one session under `.agent-traces/` in the workspace root. A thread has no end, so its session ends when no turn and no tool call is running, and the next one resumes it. The session ID is the full thread ID, so the ID in a thread's URL, or the start of it, works with `review` and `inspect`.
- The plugin passes [`--code-state`](setup.md#code-state-around-checks) with every `shell_command` call, so when the command runs a known check, `review` can tell which code it ran on.
- Prompts, commands, file contents and output are recorded, with secrets redacted. To leave them out, add `'--metadata-only'` to `HOOK` in `index.ts`. `review` then cannot tell which commands were tests.
- Amp waits for the hook before and after each tool call, usually about 0.1 seconds. An event that takes over 15 seconds is dropped. A failure to record is logged, and the tool call goes ahead.

Not covered:

- Tools that run on Amp's servers, such as `web_search`, `code_exec`, `read_thread`, `create_thread` and `Task`. Amp sends plugins no event for them. A `Task` subagent's own commands and edits are recorded in the thread's session, without marking them as the subagent's.
- The code a check ran on when it runs on a Mac satellite. The satellite has its own copy of the files. A `mac_shell` call, its output and its exit code are recorded.
- The outcome of a command that continues in the background, or that times out on a Mac satellite. `review` reports it as unknown.
- Who sent a prompt. Amp does not tell plugins, so a message from another thread, a schedule or a finished background subagent is recorded like yours, and `review` counts it as a human turn.
- Model names, token counts and cost.
- Threads that ran without the plugin. [Import them](#import-past-threads) instead.

The [capture matrix](capture-matrix.md) has no entry for threads the plugin records, so `health` prints `Capture matrix: no entry applied` and assesses no provider limitations. The list above is what is known to be missing. An imported thread uses the [Amp thread export](capture-matrix.md#amp-thread-export) entry.

### If no session appears

- Check that the plugin loaded: `amp plugins list` in the CLI, or `agent_trace_check` in the loaded plugin's tools.
- Run `agent-strace --version` in the executor's environment. It must print 0.158.0 or later. Otherwise set `AGENT_STRACE_BIN` to the full path.
- For each event it could not save, the plugin logs a line that starts with `agent-trace could not record`, with the event and the reason, such as a missing executable, the 15 second limit or a `hook error` from `agent-strace`.
- Sessions go to `.agent-traces/` in the workspace root, or to `AGENT_TRACE_DIR` when it is set in the executor's environment. Run `agent-strace list` from that root.

## Review an Amp pull request

Amp adds an `Amp-Thread-ID` trailer to each commit it makes, with a link to its thread. [`blame`](commands.md#blame) and `review --commits` read it (agent-strace 0.160.0 or later). `blame` looks the session up by the whole thread ID, so it finds a thread the plugin recorded or you imported. A trailer whose thread is not in the trace store leaves the line unknown. Nothing is fetched from ampcode.com. From the pull request's branch:

```sh
agent-strace blame calc.py:1
agent-strace review --commits origin/main..HEAD
```

```text
calc.py:1

  Commit:      be218ab45e4b (calc.py:1)
  Confidence:  exact
  Session:     T-019b2f4e-aaaa-7bbb-8ccc-0123456789ab (named by a trailer in the commit)
  Event:       #3 create_file, 2027-01-01 06:58:24 UTC
  Prompt:      Add a test for add()
```

`review` links the session by branch or by the files it wrote, as for any agent, and lists each thread the trailers name under external evidence. A thread link is `present` at low confidence, because the thread itself is not read:

```text
External evidence (commits origin/main..HEAD):
  - Amp thread https://ampcode.com/threads/T-019b2f4e-aaaa-7bbb-8ccc-0123456789ab: present (low). Amp-Thread-ID in 1 commit. ...
```

The [disclosure check](review.md#disclosure) counts the trailer as both a declaration and evidence. See [review](review.md) for the findings and the GitHub Action.

## Limits and storage

- [`changes.prompt`](https://ampcode.com/docs/customize/plugins#changes-prompt) adds instructions to **Ship** only. Open the dialog to inspect them before sending. The agent can skip a step. Keep required CI checks on the final commit.
- `compare` reads only the tests that this tool ran, never ordinary shell runs. Run one check at a time per thread. Ignored files, installed dependencies and test coverage are outside the comparison.
- The worktree's Git directory holds `amp-agent-trace/<SHA-256 of thread ID>/`. Each test creates a local AgentTrace session. It can contain file paths and Git object IDs. The tool returns a summary to the Amp thread and discards raw test output. Run the suite directly to debug a failure.
- To remove the example, remove the two plugin files, and the `/.amp/plugins/agent-trace/` line from `info/exclude` if you added it, then reload configuration. Thread recording stops with it. Local evidence stays in the Git directory and `.agent-traces/` until you remove it or discard the checkout.

## Read existing traces in Amp

To query recorded sessions, put `agent-strace` on the executor's `PATH` and merge this entry into `.amp/settings.json`. Replace the path with a dedicated trace directory visible to that executor. Use only sessions you are willing to expose to the thread. The [MCP server](mcp.md) can return complete events.

```json
{
  "amp.mcpServers": {
    "agent-trace": {
      "command": "agent-strace",
      "args": ["--trace-dir", "/absolute/path/to/project-traces", "mcp"]
    }
  }
}
```

Review and approve the workspace server in Amp, then ask it to call `list_sessions`. For the Ship example, point the server at one thread's hashed directory, the parent of its session directories. The default server reads existing evidence only. See [Amp's MCP configuration for orbs](https://ampcode.com/docs/customize/mcp#mcp-servers-in-orbs).

## Import past threads

[`agent-strace import`](commands.md#amp-threads) builds a session from the JSON that `amp threads export` prints, for threads that ran without the plugin. Its session ID is the full thread ID.

An imported session names tools and their arguments as Amp does (`shell_command`, `edit_file`, `create_file`), the same as `agent-strace hook --provider amp` records them. A thread that you import and then continue with the plugin stays one session. [`health`](commands.md#health) still grades it `partial` at best.

`review`, `blame` and `audit` read these names. `explain`, `postmortem`, `standup` and `lint` look for Claude Code's (`Bash`, `Edit`, `Write`), so for an Amp session they can miss commands and edited files. `postmortem` can also name a Mac command that passed as a tool failure.
