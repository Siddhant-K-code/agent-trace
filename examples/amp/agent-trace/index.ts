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
        cwd, timeout: 15_000, stdio: ['pipe', 'ignore', 'pipe'],
      })
      let stderr = ''
      child.stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-2_000) })
      child.on('error', reject)
      // The hook exits 0 even when it could not save the event, and says so on stderr.
      child.on('close', (code, signal) => code === 0 && !stderr.includes('hook error')
        ? resolve()
        : reject(`${signal ? `stopped by ${signal}` : `exit code ${code}`} ${stderr.trim()}`))
      child.stdin.on('error', () => {})
      child.stdin.end(JSON.stringify({ ...data, session_id: thread, cwd }))
    }).catch(error => amp.logger.log(`agent-trace could not record ${event}: ${error}`))
  // The Mac satellite runs mac_shell on its own copy of the files, so this checkout says nothing about it.
  const codeState = (tool: string) => tool === 'shell_command' ? ['--code-state'] : []

  // A thread has no end, so each turn is one start and end. A later turn resumes the same session.
  amp.on('agent.start', async ({ thread, id, message }, ctx) => {
    // Only a new thread is a startup, which writes its metadata anew. When unsure, resume: it creates a missing session.
    const isNew = await ctx.thread.messages({ full: true, from: 'start', limit: 1 })
      .then(([first]) => !first || first.id === id, () => false)
    await record('session-start', thread.id, { source: isNew ? 'startup' : 'resume' })
    await record('user-prompt', thread.id, { prompt: message })
  })
  amp.on('agent.end', async ({ thread, status, messages }) => {
    const reply = messages.findLast(message => message.role === 'assistant')
    const text = reply?.content.flatMap(part => part.type === 'text' ? [part.text] : []).join('\n')
    if (text) await record('stop', thread.id, { last_assistant_message: text })
    await record('session-end', thread.id, { reason: status })
  })
  // Amp waits for this handler, so the code is read before a check can change it.
  amp.on('tool.call', async ({ thread, toolUseID, tool, input }) => {
    await record('pre-tool', thread.id, { tool_name: tool, tool_input: input, tool_use_id: toolUseID }, codeState(tool))
    return { action: 'allow' }
  })
  amp.on('tool.result', async ({ thread, toolUseID, tool, input, status, output, error }) => {
    const shell = output as { output?: unknown; exitCode?: number } | undefined
    const failed = status !== 'done' || !!shell?.exitCode
    await record(failed ? 'post-tool-failure' : 'post-tool', thread.id, {
      tool_name: tool, tool_input: input, tool_use_id: toolUseID, exit_code: shell?.exitCode,
      tool_response: shell?.output ?? output ?? error ?? '',
    }, codeState(tool))
  })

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
