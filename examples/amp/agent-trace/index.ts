import { spawn } from 'node:child_process'
import type { PluginAPI } from '@ampcode/plugin'

export const description = 'Record threads with agent-strace, and compare the last unittest run with the commit about to ship.'

// Add '--metadata-only' to record no prompts, commands, file contents or output.
const HOOK = ['hook', '--provider', 'amp']

export default function (amp: PluginAPI) {
  amp.on('changes.prompt', event => {
    if (event.workflow !== 'ship') return
    return {
      append: [
        'For this Python project, use agent_trace_check in test mode for unittest discovery.',
        'Keep all other required checks. Before each push attempt, including after any rebase,',
        'use compare mode and report test_base, candidate, outcome and match.',
        'For action rerun, run test mode once and compare again.',
        'Stop and ask if the tool fails or the final action is anything except matches.',
        'A match applies only to this test run. Follow all existing push and review requirements.',
      ].join(' '),
    }
  })

  // A failure to record is only logged. It never stops or changes a tool call.
  const record = (event: string, thread: string, data: Record<string, unknown>, flags: string[] = []) =>
    new Promise<void>((resolve, reject) => {
      const uri = amp.system.workspaceRoot
      if (!uri) return resolve()
      const cwd = amp.helpers.filePathFromURI(uri)
      const child = spawn(process.env.AGENT_STRACE_BIN || 'agent-strace', [...HOOK, ...flags, event], {
        cwd, stdio: ['pipe', 'ignore', 'pipe'],
      })
      // Do not wait for "close": a process that the hook started can keep stderr open.
      const timer = setTimeout(() => {
        child.kill('SIGKILL')
        child.stderr.destroy()
        reject('stopped after 15 seconds')
      }, 15_000)
      let stderr = ''
      child.stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-2_000) })
      child.on('error', error => { clearTimeout(timer); reject(error) })
      // The hook exits 0 even when it could not save the event, and says so on stderr.
      child.on('close', (code, signal) => {
        clearTimeout(timer)
        if (code === 0 && !stderr.includes('hook error')) resolve()
        else reject(`${signal ? `stopped by ${signal}` : `exit code ${code}`} ${stderr.trim()}`)
      })
      child.stdin.on('error', () => {})
      child.stdin.end(JSON.stringify({ ...data, session_id: thread, cwd }))
    }).catch(error => amp.logger.log(`agent-trace could not record ${event}: ${error}`))

  // A thread has no end, so its session is open while a turn or a tool call runs, and resumed after that.
  // A background subagent's calls can start, or return, after the turn has ended.
  type Thread = { queue: Promise<void>, open: boolean, turn: boolean, calls: Set<string>, reason: string }
  const threads = new Map<string, Thread>()
  // Record one event at a time per thread, in the order Amp sent them.
  const inOrder = (id: string, step: (state: Thread) => Promise<void>) => {
    const state = threads.get(id) ?? { queue: Promise.resolve(), open: false, turn: false, calls: new Set(), reason: '' }
    threads.set(id, state)
    return state.queue = state.queue.then(() => step(state))
      .catch(error => amp.logger.log(`agent-trace could not record a step: ${error}`))
  }
  const open = async (id: string, state: Thread) => {
    if (state.open) return
    state.open = true
    // The hook creates the session when it is missing. "startup" would reset one that exists.
    await record('session-start', id, { source: 'resume' })
  }
  const closeWhenIdle = async (id: string, state: Thread) => {
    if (!state.open || state.turn || state.calls.size) return
    state.open = false
    await record('session-end', id, { reason: state.reason })
  }

  // The Mac satellite runs mac_shell on its own copy of the files, so this checkout says nothing about it.
  const codeState = (tool: string) => tool === 'shell_command' ? ['--code-state'] : []
  // mac_shell puts its exit code on the first lines of its output, below the count of files it copied.
  const macExit = /^(?:Mirrored [^\n]*\n)?Exit code (-?\d{1,10})(?:\n|$)/

  amp.on('agent.start', ({ thread, message }) => inOrder(thread.id, async state => {
    state.turn = true
    await open(thread.id, state)
    await record('user-prompt', thread.id, { prompt: message })
  }))
  amp.on('agent.end', ({ thread, status, messages }) => inOrder(thread.id, async state => {
    const reply = messages.findLast(message => message.role === 'assistant')
    const text = reply?.content.flatMap(part => part.type === 'text' ? [part.text] : []).join('\n')
    if (text) await record('stop', thread.id, { last_assistant_message: text })
    state.turn = false
    state.reason = status
    await closeWhenIdle(thread.id, state)
  }))
  // Amp waits for this handler, so the code is read before a check can change it.
  amp.on('tool.call', async ({ thread, toolUseID, tool, input }) => {
    await inOrder(thread.id, async state => {
      state.calls.add(toolUseID)
      await open(thread.id, state)
      await record('pre-tool', thread.id, { tool_name: tool, tool_input: input, tool_use_id: toolUseID }, codeState(tool))
    })
    return { action: 'allow' }
  })
  amp.on('tool.result', ({ thread, toolUseID, tool, input, status, output, error }) => inOrder(thread.id, async state => {
    const shell = output as { output?: unknown; exitCode?: number } | undefined
    const mac = tool === 'mac_shell' && typeof output === 'string' ? macExit.exec(output) : null
    const exitCode = mac ? Number(mac[1]) : shell?.exitCode
    const failed = status !== 'done' || !!exitCode
    await open(thread.id, state)
    await record(failed ? 'post-tool-failure' : 'post-tool', thread.id, {
      tool_name: tool, tool_input: input, tool_use_id: toolUseID, exit_code: exitCode,
      tool_response: shell?.output ?? output ?? error ?? '',
    }, codeState(tool))
    state.calls.delete(toolUseID)
    await closeWhenIdle(thread.id, state)
  }))

  amp.registerTool({
    name: 'agent_trace_check',
    defer: false,
    description: 'test runs python3 -m unittest discover in this workspace. compare checks the last run in this thread against HEAD without running tests. Neither mode pushes.',
    inputSchema: {
      type: 'object',
      properties: { mode: { type: 'string', enum: ['test', 'compare'] } },
      required: ['mode'],
      additionalProperties: false,
    },
    async execute({ mode }, ctx) {
      const uri = amp.system.workspaceRoot
      if (!uri || (mode !== 'test' && mode !== 'compare')) {
        throw new Error('A workspace and a valid check mode are required.')
      }
      if (ctx.signal.aborted) throw new Error('Cancelled before running the check.')
      const root = amp.helpers.filePathFromURI(uri)
      const run = await amp.$`cd ${root} && python3 .amp/plugins/agent-trace/probe.py ${mode} ${ctx.thread.id}`
      if (ctx.signal.aborted) throw new Error('Cancelled during the check. Treat as unknown.')
      if (run.exitCode !== 0) {
        throw new Error('AgentTrace unavailable. Check Python, AgentTrace, the Git root and origin/main. Treat as unknown.')
      }
      // A successful probe can report a failing test. Never return raw stderr or test logs.
      return run.stdout.trim()
    },
  })
}
