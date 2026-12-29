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

// Stands in for agent-strace: writes each event's arguments and payload to a log.
function recorder() {
  const root = mkdtempSync(join(tmpdir(), 'amp-check-'))
  const log = join(root, 'log')
  process.env.AGENT_STRACE_BIN = join(root, 'agent-strace')
  writeFileSync(process.env.AGENT_STRACE_BIN, `#!/bin/sh\nprintf '%s\\n%s\\n' "$*" "$(cat)" >> '${log}'\n`, { mode: 0o755 })
  const { handlers, logs } = host(0, pathToFileURL(root).href)
  const run = (name, event, id = 'T-example') => handlers[name]({ thread: { id }, ...event }, ctx)
  const sent = () => {
    const lines = readFileSync(log, 'utf8').trim().split('\n')
    return lines.filter((_, i) => i % 2).map((line, i) => {
      const { session_id, cwd, ...data } = JSON.parse(line)
      assert.equal(cwd, root)
      return [lines[i * 2].replace('hook --provider amp ', ''), data, session_id]
    })
  }
  return { run, sent, logs }
}
const shell = { toolUseID: 'TU-1', tool: 'shell_command', input: { command: 'make test' } }
const says = (...text) => ({ role: 'assistant', content: text.map(text => ({ type: 'text', text })) })

test('a turn reaches agent-strace hook with the data review reads', async () => {
  const { run, sent, logs } = recorder()
  const call = { tool_name: 'shell_command', tool_input: { command: 'make test' }, tool_use_id: 'TU-1' }
  const mac = { ...shell, tool: 'mac_shell' }, macCall = { ...call, tool_name: 'mac_shell' }
  const copied = 'Mirrored 1 changed and 0 removed files (9 total) to /Users/runner/repo.\n'
  // What Amp sends for a call that returned, and what the hook gets.
  const results = [
    [shell, { status: 'done', output: { output: 'no', exitCode: 2 } }, '--code-state post-tool-failure', { exit_code: 2, tool_response: 'no' }],
    [shell, { status: 'done', output: { output: 'ok', exitCode: 0 } }, '--code-state post-tool', { exit_code: 0, tool_response: 'ok' }],
    [shell, { status: 'done', output: { output: 'Exit code 0', running: true } }, '--code-state post-tool', { tool_response: 'Exit code 0' }],
    [shell, { status: 'cancelled' }, '--code-state post-tool-failure', { tool_response: '' }],
    [shell, { status: 'error', error: 'gone' }, '--code-state post-tool-failure', { tool_response: 'gone' }],
    [shell, { status: 'done', output: 'Exit code 0' }, '--code-state post-tool', { tool_response: 'Exit code 0' }],
    [mac, { status: 'done', output: 'Exit code 0' }, 'post-tool', { exit_code: 0, tool_response: 'Exit code 0' }],
    [mac, { status: 'done', output: `${copied}Exit code -9\n\nok` }, 'post-tool-failure', { exit_code: -9, tool_response: `${copied}Exit code -9\n\nok` }],
    [mac, { status: 'done', output: 'Timed out.\n\nExit code 0' }, 'post-tool', { tool_response: 'Timed out.\n\nExit code 0' }],
  ]
  await run('agent.start', { message: 'fix it' })
  for (const [use, result] of results) {
    assert.deepEqual(await run('tool.call', use), { action: 'allow' })
    await run('tool.result', { ...use, ...result })
  }
  await run('agent.end', { status: 'done', messages: [says('Early.'), says('Fixed.', 'Tests pass.'), { role: 'user', content: [] }] })
  await run('agent.start', { message: 'again' })
  await run('agent.end', { status: 'cancelled', messages: [] })

  assert.deepEqual(sent(), [
    ['session-start', { source: 'resume' }],
    ['user-prompt', { prompt: 'fix it' }],
    ...results.flatMap(([use, , event, data]) => use === mac
      ? [['pre-tool', macCall], [event, { ...macCall, ...data }]]
      : [['--code-state pre-tool', call], [event, { ...call, ...data }]]),
    ['stop', { last_assistant_message: 'Fixed.\nTests pass.' }],
    ['session-end', { reason: 'done' }],
    ['session-start', { source: 'resume' }],
    ['user-prompt', { prompt: 'again' }],
    ['session-end', { reason: 'cancelled' }],
  ].map(row => [...row, 'T-example']))
  assert.deepEqual(logs, [])
})

test('a session stays open while a call runs, and opens again for a late one', async () => {
  const { run, sent } = recorder()
  const other = { ...shell, toolUseID: 'TU-2' }, done = { status: 'done', output: { output: 'ok', exitCode: 0 } }
  const end = { status: 'done', messages: [] }
  // Not awaited: Amp does not wait for one handler before it calls the next.
  await Promise.all([
    run('agent.start', { message: 'go' }), run('tool.call', shell), run('agent.end', end),
    run('agent.start', { message: 'more' }, 'T-other'),
    run('agent.start', { message: 'next' }), run('agent.end', end), run('tool.result', { ...shell, ...done }),
    run('tool.call', other), run('tool.result', { ...other, ...done }),
  ])
  const events = id => sent().filter(row => row[2] === id).map(row => row[0].replace('--code-state ', ''))
  assert.deepEqual(events('T-example'), [
    'session-start', 'user-prompt', 'pre-tool', 'user-prompt', 'post-tool', 'session-end',
    'session-start', 'pre-tool', 'post-tool', 'session-end',
  ])
  assert.deepEqual(events('T-other'), ['session-start', 'user-prompt'])
})

test('a failure to record is logged and never stops a tool call', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'amp-check-'))
  const script = (name, body) => {
    writeFileSync(join(dir, name), `#!/bin/sh\n${body}\n`, { mode: 0o755 })
    return join(dir, name)
  }
  const full = script('full', 'head -c 100000 /dev/zero | tr "\\0" x >&2\necho "agent-strace hook error: disk full" >&2')
  const killed = script('killed', 'kill -TERM $$')
  const input = { command: 'x'.repeat(5_000_000) } // a hook that exits early closes the pipe
  const call = async bin => {
    process.env.AGENT_STRACE_BIN = bin
    const { handlers, logs } = host(0, pathToFileURL(dir).href)
    const thread = { id: 'T-example' }
    // The session start, then the call.
    assert.deepEqual(await handlers['tool.call']({ ...shell, thread, input }, ctx), { action: 'allow' })
    return logs
  }
  assert.match((await call('/nonexistent/agent-strace'))[1], /pre-tool: .*ENOENT/)
  const logs = await call(full)
  assert.match(logs[1], /disk full/)
  assert.ok(logs[1].length < 3_000)
  assert.match((await call(killed))[1], /stopped by SIGTERM/)

  // A hook that hangs, whose own child holds stderr open.
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const hung = call(script('hung', 'sleep 20'))
  for (let i = 0; i < 2; i++) {
    await new Promise(resolve => setImmediate(resolve))
    t.mock.timers.tick(15_000)
  }
  assert.match((await hung)[1], /stopped after 15 seconds/)
})

test('nothing is recorded without a workspace', async () => {
  const { handlers, logs } = host(0, null)
  process.env.AGENT_STRACE_BIN = '/nonexistent/agent-strace'
  assert.deepEqual(await handlers['tool.call']({ ...shell, thread: { id: 'T-example' } }, ctx), { action: 'allow' })
  assert.deepEqual(logs, [])
})
