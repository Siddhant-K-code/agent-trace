// Run with Node 24+ using node --test examples/amp/check.mjs. No Amp account needed.
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { pathToFileURL } from 'node:url'
import plugin from './agent-trace/index.ts'

function host(exitCode = 0, workspaceRoot = 'file:///work/my%20project') {
  let tool
  const calls = [], handlers = {}, logs = []
  plugin({
    on(name, handler) { handlers[name] = handler },
    logger: { log: message => logs.push(message) },
    registerTool(definition) { tool = definition },
    system: { workspaceRoot },
    helpers: { filePathFromURI: uri => decodeURI(new URL(uri).pathname) },
    $(strings, ...args) {
      calls.push(args)
      return { exitCode, stdout: '{"action":"stop"}\n', stderr: 'private test details' }
    },
  })
  return { prompt: handlers['changes.prompt'], handlers, logs, tool, calls }
}

const ctx = { thread: { id: 'T-example' }, signal: new AbortController().signal }

test('only Ship asks the agent to check before each push', () => {
  const { prompt, tool } = host()
  assert.equal(prompt({ workflow: 'push_branch' }), undefined)
  const { append } = prompt({ workflow: 'ship' })
  assert.ok(append.includes(tool.name))
  assert.match(append, /before each push/i)
})

test('the helper gets the workspace, fixed mode and current thread', async () => {
  const { tool, calls } = host()
  const output = await tool.execute({ mode: 'compare' }, ctx)
  assert.equal(output, '{"action":"stop"}')
  assert.deepEqual(calls, [['/work/my project', 'compare', 'T-example']])
  await assert.rejects(tool.execute({ mode: 'push' }, ctx))
  await assert.rejects(tool.execute({ mode: 'test' }, { ...ctx, signal: AbortSignal.abort() }))
  assert.equal(calls.length, 1)
})

test('a helper error never returns the captured output', async () => {
  const { tool } = host(1)
  await assert.rejects(tool.execute({ mode: 'test' }, ctx), error => {
    assert.match(error.message, /unknown/)
    assert.doesNotMatch(error.message, /private test details/)
    return true
  })
})

test('cancelling during a check discards the reply', async () => {
  const { tool } = host()
  const controller = new AbortController()
  const pending = tool.execute({ mode: 'test' }, { ...ctx, signal: controller.signal })
  controller.abort()
  await assert.rejects(pending, /Cancelled during the check/)
})

test('a turn reaches agent-strace hook in order', async () => {
  const root = mkdtempSync(join(tmpdir(), 'amp-check-'))
  const log = join(root, 'log')
  process.env.AGENT_STRACE_BIN = join(root, 'agent-strace')
  writeFileSync(process.env.AGENT_STRACE_BIN, `#!/bin/sh\necho "$*" >> '${log}'\ncat >> '${log}'\necho >> '${log}'\n`, { mode: 0o755 })
  const { handlers, logs } = host(0, pathToFileURL(root).href)
  const thread = { id: 'T-example', messages: async () => [{ id: 1 }] }
  const run = (name, event) => handlers[name]({ thread, ...event }, { thread })
  const shell = { toolUseID: 'TU-1', tool: 'shell_command', input: { command: 'make test' } }
  const mac = { ...shell, toolUseID: 'TU-2', tool: 'mac_shell' }

  await run('agent.start', { id: 1, message: 'fix it' })
  assert.deepEqual(await run('tool.call', shell), { action: 'allow' })
  await run('tool.result', { ...shell, status: 'done', output: { output: 'no', exitCode: 2 } })
  await run('tool.result', { ...shell, status: 'done', output: { output: 'ok', exitCode: 0 } })
  await run('tool.call', mac)
  await run('tool.result', { ...mac, status: 'done', output: 'Exit code 0' })
  await run('agent.end', { status: 'done', messages: [{ role: 'assistant', content: [{ type: 'text', text: 'Fixed.' }, { type: 'text', text: 'Tests pass.' }] }] })
  await run('agent.start', { id: 9, message: 'again' })
  thread.messages = async () => { throw new Error('offline') }
  await run('agent.start', { id: 10, message: 'more' })

  const lines = readFileSync(log, 'utf8').trim().split('\n')
  const sent = lines.filter((_, i) => i % 2).map(line => JSON.parse(line))
  assert.deepEqual(lines.filter((_, i) => i % 2 === 0).map(line => line.replace('hook --provider amp ', '')), [
    'session-start', 'user-prompt', '--code-state pre-tool', '--code-state post-tool-failure',
    '--code-state post-tool', 'pre-tool', 'post-tool', 'stop', 'session-end', 'session-start', 'user-prompt',
    'session-start', 'user-prompt',
  ])
  assert.ok(sent.every(data => data.session_id === 'T-example' && data.cwd === root))
  assert.deepEqual(sent.slice(3, 5).map(data => [data.exit_code, data.tool_response]), [[2, 'no'], [0, 'ok']])
  assert.equal(sent[7].last_assistant_message, 'Fixed.\nTests pass.')
  assert.deepEqual([sent[0].source, sent[9].source, sent[11].source], ['startup', 'resume', 'resume'])
  assert.deepEqual(logs, [])
})

test('a failure to record is logged and never stops a tool call', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'amp-check-'))
  const [bin, hung] = [join(dir, 'agent-strace'), join(dir, 'hung')]
  writeFileSync(bin, '#!/bin/sh\nhead -c 100000 /dev/zero | tr "\\0" x >&2\necho "agent-strace hook error: disk full" >&2\n', { mode: 0o755 })
  writeFileSync(hung, '#!/bin/sh\nkill -TERM $$\n', { mode: 0o755 }) // as the time limit does
  const { handlers, logs } = host(0, pathToFileURL(tmpdir()).href)
  const event = { thread: ctx.thread, toolUseID: 'TU-1', tool: 'shell_command', input: { command: 'ls' } }
  for (process.env.AGENT_STRACE_BIN of ['/nonexistent/agent-strace', bin, hung]) {
    assert.deepEqual(await handlers['tool.call'](event, ctx), { action: 'allow' })
  }
  assert.equal(logs.length, 3)
  assert.match(logs[1], /disk full/)
  assert.ok(logs[1].length < 3_000)
  assert.match(logs[2], /stopped by SIGTERM/)
})
