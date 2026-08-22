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

/**
 * Connects successfully exactly once; every later attempt (i.e. the
 * reconnect after that first bot disconnects) returns a bare `EventEmitter`
 * that never emits `spawn`/`end`/`error`, so `connectWithBackoff`'s retry
 * hangs forever. Used to pin the runtime in the "disconnected, reconnect
 * still pending" gap with no race against an actual reconnect completing.
 */
function connectOnceThenHang(): { connect: () => Bot; bots: FakeBot[] } {
  const bots: FakeBot[] = []
  let attempts = 0
  function connect(): Bot {
    attempts += 1
    if (attempts === 1) {
      const bot = new FakeBot(0)
      bots.push(bot)
      setImmediate(() => bot.emit('spawn'))
      return bot as unknown as Bot
    }
    return new EventEmitter() as unknown as Bot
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

test('an existing connection dropping swaps ctx.bot/ctx.reflex to a fresh pair and restarts the chat server', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })

  // Both the fake close() and the fake startChat() append to one shared,
  // ordered log, and close() has a genuine artificial async gap (a mocked
  // setTimeout, not a synchronous side effect). This is what lets the test
  // actually distinguish "close() was called" from "close() was awaited to
  // completion before the next startChat() began": review of commit
  // 8677a62 found that a fire-and-forget `chatHandle.close()` (the `await`
  // dropped) still passed a same-tick call-counter assertion, because the
  // counter incremented synchronously regardless of whether the caller
  // awaited the returned promise. A real async gap plus an ordered log is
  // the only way to catch that regression.
  const CLOSE_DELAY_MS = 20
  const log: string[] = []
  const calls: Array<{ bot: Bot; socketPath: string }> = []
  const handles: Array<{ closeCalls: number }> = []
  async function startChat(bot: Bot, socketPath: string): Promise<ChatServerHandle> {
    calls.push({ bot, socketPath })
    const record = { closeCalls: 0 }
    handles.push(record)
    log.push('startChat-called')
    return {
      async close(): Promise<void> {
        log.push('close-start')
        record.closeCalls += 1
        await new Promise<void>((resolve) => setTimeout(resolve, CLOSE_DELAY_MS))
        log.push('close-end')
      },
    }
  }

  const { connect, bots } = flakyConnect(0)
  const runtime = await build({ connect, startChat })

  await waitFor(() => calls.length === 1)
  const firstBot = bots[0]!
  const firstReflex = runtime.reflex
  const firstChat = runtime.chat
  log.length = 0 // only the reconnect's close-then-start ordering matters below

  firstBot.emit('end')

  // waitFor's own setImmediate-based polling is safe alongside a mocked
  // setTimeout (same pattern as test/chat/server.test.ts), but the mocked
  // clock still has to be driven forward by hand for close()'s setTimeout
  // to ever fire.
  const deadline = Date.now() + 2000
  while (calls.length < 2) {
    if (Date.now() > deadline) throw new Error('timed out waiting for the reconnect to start a new chat server')
    t.mock.timers.tick(CLOSE_DELAY_MS)
    await new Promise<void>((resolve) => setImmediate(resolve))
  }
  // Drain a few more mocked-timer ticks so close()'s pending setTimeout
  // (scheduled whenever chatHandle.close() actually ran, which itself
  // depends on the await under test) gets a chance to fire and push
  // "close-end" -- regardless of whether it landed before or after
  // startChat-called. Without this, a fire-and-forget close() can leave
  // "close-end" simply never logged by the time we inspect it below,
  // which would fail the weaker "both must be logged" assertion instead
  // of clearly demonstrating the ordering violation.
  for (let i = 0; i < 5; i += 1) {
    t.mock.timers.tick(CLOSE_DELAY_MS)
    await new Promise<void>((resolve) => setImmediate(resolve))
  }

  assert.notEqual(runtime.bot, firstBot)
  assert.equal(runtime.bot, bots[1])
  assert.notEqual(runtime.reflex, firstReflex)
  assert.ok(runtime.reflex instanceof ReflexRunner)
  assert.ok(runtime.reflex.isRunning())
  assert.notEqual(runtime.chat, firstChat)
  assert.equal(handles[0]?.closeCalls, 1, 'the previous chat server was closed before the new one started')

  const closeEndIdx = log.indexOf('close-end')
  const startChatIdx = log.indexOf('startChat-called')
  assert.ok(closeEndIdx !== -1 && startChatIdx !== -1, 'both close-end and startChat-called must be logged')
  assert.ok(
    closeEndIdx < startChatIdx,
    'chatHandle.close() must be awaited to completion before the next startChat() begins'
  )
})

// --- ctx.reflex resets to disconnected alongside ctx.bot -----------------------

test('after the bot disconnects, get_status degrades recentEvents to unknown too, not just the bot-derived fields', async () => {
  const { connect, bots } = connectOnceThenHang()
  const { startChat, calls } = fakeStartChat()
  const runtime = await build({ connect, startChat })

  await waitFor(() => calls.length === 1)
  const client = await connectedClient(runtime)

  const beforeDisconnect = await client.callTool({ name: 'get_status', arguments: {} })
  const before = JSON.parse((beforeDisconnect.content as Array<{ text: string }>)[0]!.text)
  assert.notEqual(
    before.recentEvents,
    'unknown',
    'sanity: the reflex is live (an empty array, not unknown) before disconnect'
  )

  const firstBot = bots[0]!
  firstBot.emit('end')
  // connectOnceThenHang's reconnect attempt never resolves, so once ctx.bot
  // flips away from the dead first bot it stays disconnected for the rest
  // of the test -- there is no race to lose here.
  await waitFor(() => runtime.bot !== (firstBot as unknown as Bot))

  const afterDisconnect = await client.callTool({ name: 'get_status', arguments: {} })
  const after = JSON.parse((afterDisconnect.content as Array<{ text: string }>)[0]!.text)
  assert.equal(after.health, 'unknown')
  assert.equal(after.food, 'unknown')
  assert.equal(after.position, 'unknown')
  assert.equal(
    after.recentEvents,
    'unknown',
    "ctx.reflex must also reset to the disconnected placeholder on disconnect, not keep serving the old ReflexRunner's stale history"
  )
})
