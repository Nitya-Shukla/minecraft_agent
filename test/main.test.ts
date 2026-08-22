import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { fileURLToPath } from 'node:url'
import type { Bot } from 'mineflayer'
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { InMemoryTransport } from '@modelcontextprotocol/sdk/inMemory.js'
import { buildRuntime } from '../src/main.ts'
import { DISCONNECTED_MESSAGE } from '../src/runtime.ts'
import { ReflexRunner } from '../src/reflex/runner.ts'
import type { ChatServerHandle } from '../src/chat/server.ts'
import type { Runtime, BuildRuntimeOptions } from '../src/runtime.ts'

const execFileAsync = promisify(execFile)

/**
 * A real EventEmitter shaped like the slice of `Bot` the runtime and the
 * `abort` tool touch: `spawn`/`end`/`error` for connection-outcome
 * simulation, `pathfinder`/`stopDigging` so a real `abort()` call
 * succeeds. No hand-rolled protocol -- the runtime subscribes to this
 * exactly as it would a real mineflayer bot (same pattern as
 * test/chat/server.test.ts's FakeBot).
 */
class FakeBot extends EventEmitter {
  readonly id: number
  pathfinder: { goal: unknown; setGoal: (g: unknown) => void } = { goal: null, setGoal: () => {} }
  constructor(id: number) {
    super()
    this.id = id
  }
  stopDigging(): void {}
}

const TINY_BACKOFF = { initialMs: 1, maxMs: 4, factor: 2 }

/** Connects that fail `failCount` times (via `error`) before spawning. */
function flakyConnect(failCount: number): { connect: () => Bot; bots: FakeBot[] } {
  const bots: FakeBot[] = []
  let attempts = 0
  function connect(): Bot {
    const bot = new FakeBot(attempts)
    const shouldFail = attempts < failCount
    attempts += 1
    bots.push(bot)
    setImmediate(() => {
      if (shouldFail) bot.emit('error', new Error(`connection refused #${bot.id}`))
      else bot.emit('spawn')
    })
    return bot as unknown as Bot
  }
  return { connect, bots }
}

/** A `startChat` fake recording every call and every handle it hands back. */
function fakeStartChat(): {
  startChat: (bot: Bot, socketPath: string) => Promise<ChatServerHandle>
  calls: Array<{ bot: Bot; socketPath: string }>
  handles: Array<{ closeCalls: number }>
} {
  const calls: Array<{ bot: Bot; socketPath: string }> = []
  const handles: Array<{ closeCalls: number }> = []
  async function startChat(bot: Bot, socketPath: string): Promise<ChatServerHandle> {
    calls.push({ bot, socketPath })
    const record = { closeCalls: 0 }
    handles.push(record)
    return {
      async close(): Promise<void> {
        record.closeCalls += 1
      },
    }
  }
  return { startChat, calls, handles }
}

/** Polls `predicate` on real timers -- see test/chat/server.test.ts for precedent. */
async function waitFor(predicate: () => boolean, timeoutMs = 2000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error('timed out waiting for condition')
    await new Promise<void>((resolve) => setImmediate(resolve))
  }
}

/** Same pattern as test/mcp/server.test.ts: a real Client over InMemoryTransport. */
async function connectedClient(runtime: Runtime): Promise<Client> {
  const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair()
  const client = new Client({ name: 'test-client', version: '1.0.0' })
  await Promise.all([client.connect(clientTransport), runtime.server.connect(serverTransport)])
  return client
}

function build(opts: BuildRuntimeOptions): Promise<Runtime> {
  return buildRuntime({ socketPath: 'unused-in-tests', backoff: TINY_BACKOFF, ...opts })
}

// --- Ruling B: exact not-connected error, end to end -----------------------

test('a tool call against a not-yet-connected bot resolves isError with the exact reconnecting message', async () => {
  // Never resolves: connect() returns a bot that never emits spawn/end/error,
  // so ctx.bot stays the disconnected placeholder for the life of the test.
  const { startChat } = fakeStartChat()
  const runtime = await build({ connect: () => new EventEmitter() as unknown as Bot, startChat })
  const client = await connectedClient(runtime)

  // Deliberately not get_status: it wraps every field in its own safe()
  // try/catch and would degrade to 'unknown' rather than exercising the
  // isError path this test is actually about (task-15-brief.md Ruling B.1).
  const result = await client.callTool({ name: 'abort', arguments: {} })

  assert.equal(result.isError, true)
  const content = result.content as Array<{ type: string; text: string }>
  assert.equal(content[0]?.text, DISCONNECTED_MESSAGE)
})

// --- failing-then-succeeding connection -------------------------------------

test('a connection that fails twice then succeeds retries, answers not-connected meanwhile, and only wires reflex/chat after success', async () => {
  const { connect, bots } = flakyConnect(2)
  const { startChat, calls } = fakeStartChat()
  const runtime = await build({ connect, startChat })

  // buildRuntime resolves before the first attempt's outcome is even known
  // (Ruling A) -- a tool call right now must see the not-connected error.
  const client = await connectedClient(runtime)
  const duringFailure = await client.callTool({ name: 'abort', arguments: {} })
  assert.equal(duringFailure.isError, true)
  assert.equal((duringFailure.content as Array<{ text: string }>)[0]?.text, DISCONNECTED_MESSAGE)
  assert.equal(calls.length, 0, 'chat must not start before a connection succeeds')

  await waitFor(() => calls.length === 1)

  assert.equal(bots.length, 3, 'two failed attempts plus the one that succeeded')
  assert.equal(runtime.bot, bots[2], 'ctx.bot is the bot from the successful attempt')
  assert.ok(runtime.reflex instanceof ReflexRunner)
  assert.ok(runtime.reflex.isRunning(), 'reflex only starts once a connection succeeds')
  assert.equal(calls[0]?.bot, bots[2])

  const afterSuccess = await client.callTool({ name: 'abort', arguments: {} })
  assert.notEqual(afterSuccess.isError, true)
})

// --- immediate success -------------------------------------------------------

test('a connection that succeeds immediately wires reflex then chat, in order, and serves tool calls normally', async () => {
  const { connect, bots } = flakyConnect(0)
  const { startChat, calls } = fakeStartChat()
  const runtime = await build({ connect, startChat })

  await waitFor(() => calls.length === 1)

  assert.equal(bots.length, 1)
  assert.equal(runtime.bot, bots[0])
  assert.ok(runtime.reflex instanceof ReflexRunner)
  assert.ok(runtime.reflex.isRunning())
  assert.equal(calls[0]?.bot, bots[0])

  const client = await connectedClient(runtime)
  const result = await client.callTool({ name: 'abort', arguments: {} })
  assert.notEqual(result.isError, true)
  assert.deepEqual(JSON.parse((result.content as Array<{ text: string }>)[0]!.text), {
    aborted: true,
    wasActive: false,
  })
})

// --- nothing hits stdout -----------------------------------------------------

test('nothing writes to stdout across a failed-then-succeeded buildRuntime run', async () => {
  // Run as a bare child process rather than monkey-patching
  // process.stdout.write in-process: node --test's own reporter writes to
  // stdout as tests complete, so an in-process spy would also count the
  // harness's own output, not just buildRuntime's. See
  // test/fixtures/stdout-check.ts for the actual failed-then-succeeded
  // scenario this runs.
  const fixturePath = fileURLToPath(new URL('./fixtures/stdout-check.ts', import.meta.url))
  const { stdout } = await execFileAsync(process.execPath, ['--import', 'tsx', fixturePath])
  assert.equal(stdout, '')
})

// --- disconnect and reconnect -------------------------------------------------

test('an existing connection dropping swaps ctx.bot/ctx.reflex to a fresh pair and restarts the chat server', async () => {
  const { connect, bots } = flakyConnect(0)
  const { startChat, calls, handles } = fakeStartChat()
  const runtime = await build({ connect, startChat })

  await waitFor(() => calls.length === 1)
  const firstBot = bots[0]!
  const firstReflex = runtime.reflex
  const firstChat = runtime.chat

  firstBot.emit('end')
  await waitFor(() => calls.length === 2)

  assert.notEqual(runtime.bot, firstBot)
  assert.equal(runtime.bot, bots[1])
  assert.notEqual(runtime.reflex, firstReflex)
  assert.ok(runtime.reflex instanceof ReflexRunner)
  assert.ok(runtime.reflex.isRunning())
  assert.notEqual(runtime.chat, firstChat)
  assert.equal(handles[0]?.closeCalls, 1, 'the previous chat server was closed before the new one started')
})
