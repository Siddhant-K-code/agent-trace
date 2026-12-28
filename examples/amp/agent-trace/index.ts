import type { PluginAPI } from '@ampcode/plugin'

export const description = 'Compare the last unittest run in this thread with the commit about to ship.'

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
