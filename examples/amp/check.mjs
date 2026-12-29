// Run with Node 24+ using node --test examples/amp/check.mjs. No Amp account needed.
import assert from 'node:assert/strict'
import test from 'node:test'
import plugin from './agent-trace/index.ts'

function host(exitCode = 0) {
  let prompt, tool
  const calls = []
  plugin({
    on(name, handler) {
      assert.equal(name, 'changes.prompt')
      prompt = handler
    },
    registerTool(definition) { tool = definition },
    system: { workspaceRoot: 'file:///work/my%20project' },
    helpers: { filePathFromURI: uri => decodeURI(new URL(uri).pathname) },
    $(strings, ...args) {
      calls.push(args)
      return { exitCode, stdout: '{"action":"stop"}\n', stderr: 'private test details' }
    },
  })
  return { prompt, tool, calls }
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
