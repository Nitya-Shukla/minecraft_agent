import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import net from 'node:net'
import fs from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import type { Bot } from 'mineflayer'
import { startChatServer } from '../../src/chat/server.ts'
import { SAY_INTERVAL_MS } from '../../src/chat/say.ts'

/**
 * A real EventEmitter shaped like the slice of `Bot` this module touches:
 * `username`, a spy-able `chat()`, and real `on`/`emit` for the `chat`
 * event. No hand-rolled protocol simulation -- `startChatServer` subscribes
 * to this exactly as it would a real mineflayer bot.
 */
class FakeBot extends EventEmitter {
  username: string
  chatLog: string[] = []

  constructor(username = 'mc_agent') {
    super()
    this.username = username
  }

  chat(message: string): void {
    this.chatLog.push(message)
  }
}

function socketPath(): string {
  return path.join(os.tmpdir(), `mc-chat-test-${process.pid}-${Math.random().toString(36).slice(2)}.sock`)
}

/** Buffers a client socket's newline-delimited JSON lines as they arrive. */
function collectLines(socket: net.Socket): { lines: unknown[] } {
  const state = { lines: [] as unknown[] }
  let buffer = ''
  socket.on('data', (chunk: Buffer) => {
    buffer += chunk.toString('utf8')
    let newlineAt = buffer.indexOf('\n')
    while (newlineAt !== -1) {
      const line = buffer.slice(0, newlineAt)
      buffer = buffer.slice(newlineAt + 1)
      newlineAt = buffer.indexOf('\n')
      if (line.trim()) state.lines.push(JSON.parse(line))
    }
  })
  return state
}

function sendLine(socket: net.Socket, payload: unknown): void {
  socket.write(`${JSON.stringify(payload)}\n`)
}

function connect(path: string): Promise<net.Socket> {
  return new Promise((resolve, reject) => {
    const socket = net.connect(path)
    socket.once('connect', () => resolve(socket))
    socket.once('error', reject)
  })
}

/** Polls `predicate` on real timers -- safe to use even when a test has mocked `setTimeout`. */
async function waitFor(predicate: () => boolean, timeoutMs = 2000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error('timed out waiting for condition')
    await new Promise<void>((resolve) => setImmediate(resolve))
  }
}

async function withServer(
  fn: (ctx: { bot: FakeBot; sockPath: string; close: () => Promise<void> }) => Promise<void>
): Promise<void> {
  const bot = new FakeBot()
  const sockPath = socketPath()
  const handle = await startChatServer(bot as unknown as Bot, sockPath)
  try {
    await fn({ bot, sockPath, close: handle.close })
  } finally {
    await handle.close()
    await fs.rm(sockPath, { force: true })
  }
}

test('a connecting client immediately receives a ready message', async () => {
  await withServer(async ({ bot, sockPath }) => {
    const client = await connect(sockPath)
    const collected = collectLines(client)
    await waitFor(() => collected.lines.length >= 1)
    assert.deepEqual(collected.lines[0], { event: 'ready', username: bot.username })
    client.destroy()
  })
})

test('the bot never echoes its own chat back to a client', async () => {
  await withServer(async ({ bot, sockPath }) => {
    const client = await connect(sockPath)
    const collected = collectLines(client)
    await waitFor(() => collected.lines.length >= 1) // wait for `ready`

    bot.emit('chat', bot.username, 'talking to myself')
    // Give the (absent) push a chance to arrive if it were wrongly sent.
    await new Promise((resolve) => setImmediate(resolve))
    await new Promise((resolve) => setImmediate(resolve))

    assert.equal(collected.lines.length, 1, 'only the initial ready message should have arrived')
    client.destroy()
  })
})

test('a chat from someone else is pushed with the right shape', async () => {
  await withServer(async ({ bot, sockPath }) => {
    const client = await connect(sockPath)
    const collected = collectLines(client)
    await waitFor(() => collected.lines.length >= 1) // ready

    bot.emit('chat', 'glitchxx0', 'hermes get wood')
    await waitFor(() => collected.lines.length >= 2)

    const pushed = collected.lines[1] as Record<string, unknown>
    assert.equal(pushed.event, 'chat')
    assert.equal(pushed.username, 'glitchxx0')
    assert.equal(pushed.message, 'hermes get wood')
    assert.equal(typeof pushed.timestamp, 'number')
    client.destroy()
  })
})

test('multiple subscribers all receive a broadcasted chat event', async () => {
  await withServer(async ({ bot, sockPath }) => {
    const clientA = await connect(sockPath)
    const clientB = await connect(sockPath)
    const collectedA = collectLines(clientA)
    const collectedB = collectLines(clientB)
    await waitFor(() => collectedA.lines.length >= 1)
    await waitFor(() => collectedB.lines.length >= 1)

    bot.emit('chat', 'someone', 'hello everyone')
    await waitFor(() => collectedA.lines.length >= 2)
    await waitFor(() => collectedB.lines.length >= 2)

    assert.equal((collectedA.lines[1] as { message: string }).message, 'hello everyone')
    assert.equal((collectedB.lines[1] as { message: string }).message, 'hello everyone')
    clientA.destroy()
    clientB.destroy()
  })
})

test('a client disconnecting mid-write does not throw and does not affect other clients', async () => {
  await withServer(async ({ bot, sockPath }) => {
    const clientA = await connect(sockPath)
    const clientB = await connect(sockPath)
    const collectedB = collectLines(clientB)
    await waitFor(() => collectedB.lines.length >= 1)

    // Destroy A right as a broadcast is about to happen.
    clientA.destroy()

    assert.doesNotThrow(() => {
      bot.emit('chat', 'someone', 'still here')
    })

    await waitFor(() => collectedB.lines.length >= 2)
    assert.equal((collectedB.lines[1] as { message: string }).message, 'still here')
    clientB.destroy()
  })
})

test('malformed JSON from a client does not crash the server', async () => {
  await withServer(async ({ bot, sockPath }) => {
    const client = await connect(sockPath)
    const collected = collectLines(client)
    await waitFor(() => collected.lines.length >= 1)

    client.write('not json at all\n')
    client.write('{"type":"unknown-thing"}\n')
    await new Promise((resolve) => setImmediate(resolve))

    // A subsequent well-formed `say` still works.
    sendLine(client, { type: 'say', message: 'still alive' })
    await waitFor(() => bot.chatLog.length >= 1)
    assert.equal(bot.chatLog[0], 'still alive')
    client.destroy()
  })
})

test('say() over 250 characters is split into multiple bot.chat() calls, none over the limit', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  await withServer(async ({ bot, sockPath }) => {
    const client = await connect(sockPath)
    const collected = collectLines(client)
    await waitFor(() => collected.lines.length >= 1)

    const longMessage = Array.from({ length: 60 }, (_, i) => `word${i}`).join(' ')
    assert.ok(longMessage.length > 250)
    sendLine(client, { type: 'say', message: longMessage })

    await waitFor(() => bot.chatLog.length >= 1)
    assert.ok(bot.chatLog[0]!.length <= 250)

    // Drain the rest of the pacing queue.
    while (bot.chatLog.length < 2) {
      t.mock.timers.tick(SAY_INTERVAL_MS)
      await new Promise((resolve) => setImmediate(resolve))
    }
    for (const line of bot.chatLog) {
      assert.ok(line.length <= 250, `line exceeds 250 chars: ${line.length}`)
    }
    client.destroy()
  })
})

test('two separate say() calls are paced one line per interval, not sent immediately', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  await withServer(async ({ bot, sockPath }) => {
    const client = await connect(sockPath)
    const collected = collectLines(client)
    await waitFor(() => collected.lines.length >= 1)

    sendLine(client, { type: 'say', message: 'first' })
    await waitFor(() => bot.chatLog.length >= 1)
    assert.equal(bot.chatLog[0], 'first')

    sendLine(client, { type: 'say', message: 'second' })
    // Give the server time to receive and queue the second line.
    await new Promise((resolve) => setImmediate(resolve))
    await new Promise((resolve) => setImmediate(resolve))

    assert.equal(bot.chatLog.length, 1, 'second call must not fire before the pacing window')

    t.mock.timers.tick(SAY_INTERVAL_MS - 1)
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(bot.chatLog.length, 1, `must still not have fired at ${SAY_INTERVAL_MS - 1}ms`)

    t.mock.timers.tick(1)
    await waitFor(() => bot.chatLog.length >= 2)
    assert.equal(bot.chatLog[1], 'second')
    client.destroy()
  })
})

test('markdown emphasis is flattened but underscores are left completely alone', async () => {
  await withServer(async ({ bot, sockPath }) => {
    const client = await connect(sockPath)
    const collected = collectLines(client)
    await waitFor(() => collected.lines.length >= 1)

    sendLine(client, {
      type: 'say',
      message: '**bold** *italic* ~~gone~~ `code` oak_log _stays_exactly_as_is_',
    })
    await waitFor(() => bot.chatLog.length >= 1)
    assert.equal(bot.chatLog[0], 'bold italic gone code oak_log _stays_exactly_as_is_')
    client.destroy()
  })
})

test('close() shuts the server and client sockets down cleanly', async () => {
  const bot = new FakeBot()
  const sockPath = socketPath()
  const handle = await startChatServer(bot as unknown as Bot, sockPath)
  const client = await connect(sockPath)
  // Put the socket in flowing mode so it actually notices the server's
  // close (a paused readable with nothing consuming it never observes
  // EOF) -- every other test uses `collectLines`, which does this too.
  client.resume()
  await handle.close()
  await waitFor(() => client.destroyed || client.readyState === 'closed')
  await fs.rm(sockPath, { force: true })
})
