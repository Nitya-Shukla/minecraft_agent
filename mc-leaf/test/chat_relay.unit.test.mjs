// mc-leaf/test/chat_relay.unit.test.mjs
//
// Unit tests for the chat relay (chat_relay.mjs), driven by a stub bot and
// in-memory streams -- no Minecraft server, mirroring the harness style of
// primitives.unit.test.mjs. The relay is an event stream, not RPC: stdout
// carries ready/chat/error events, stdin carries `say` commands.
import { test } from 'node:test'
import assert from 'node:assert'
import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import readline from 'node:readline'
import { Writable } from 'node:stream'
import {
  createRelay,
  splitChatMessage,
  flattenMarkdown,
  CHAT_MAX_LENGTH,
  CHAT_SEND_INTERVAL_MS,
} from '../chat_relay.mjs'

// A stub mineflayer bot: an EventEmitter with a username and a recording
// chat() -- the only surface the relay touches.
function stubChatBot({ username = 'hermes' } = {}) {
  const bot = new EventEmitter()
  bot.username = username
  bot.chatCalls = [] // { msg, at } in send order
  bot.chat = (msg) => bot.chatCalls.push({ msg, at: Date.now() })
  return bot
}

function relayHarness({ username = 'hermes', sendIntervalMs = 10, maxLen, onFatal } = {}) {
  const bot = stubChatBot({ username })
  const input = new PassThrough()
  const output = new PassThrough()
  const errLines = []
  const errput = new Writable({
    write(chunk, enc, cb) { errLines.push(chunk.toString()); cb() },
  })
  createRelay({ bot, input, output, errput, sendIntervalMs, maxLen, onFatal })

  const events = []
  const waiters = []
  const rl = readline.createInterface({ input: output })
  rl.on('line', (line) => {
    const msg = JSON.parse(line)
    const w = waiters.shift()
    if (w) w(msg)
    else events.push(msg)
  })
  const nextEvent = () =>
    new Promise((resolve, reject) => {
      if (events.length) return resolve(events.shift())
      waiters.push(resolve)
      setTimeout(() => reject(new Error('timed out waiting for an event line')), 2000)
    })
  const send = (msg) => input.write(JSON.stringify(msg) + '\n')
  const sendRaw = (s) => input.write(s)
  // Poll until the bot has sent `n` chat lines (drain is timer-driven).
  const waitForChats = (n, timeoutMs = 2000) =>
    new Promise((resolve, reject) => {
      const t0 = Date.now()
      const check = () => {
        if (bot.chatCalls.length >= n) return resolve(bot.chatCalls)
        if (Date.now() - t0 > timeoutMs) return reject(new Error(`timed out waiting for ${n} chat sends (got ${bot.chatCalls.length})`))
        setTimeout(check, 2)
      }
      check()
    })
  return { bot, send, sendRaw, nextEvent, waitForChats, errLines, pendingEvents: events }
}

// --- ready event ---

test('emits a single ready event with the username once the bot spawns', async () => {
  const h = relayHarness({ username: 'hermes' })
  h.bot.emit('spawn')
  assert.deepStrictEqual(await h.nextEvent(), { type: 'ready', username: 'hermes' })
  // A second spawn (should not happen, but mineflayer re-emits on respawn)
  // must not produce a second ready.
  h.bot.emit('spawn')
  await new Promise((r) => setTimeout(r, 30))
  assert.deepStrictEqual(h.pendingEvents, [])
})

// --- incoming chat ---

test('relays a player chat message as a chat event with a float epoch timestamp', async () => {
  const h = relayHarness()
  const before = Date.now() / 1000
  h.bot.emit('chat', 'glitchxx0', 'hermes get me wood')
  const ev = await h.nextEvent()
  const after = Date.now() / 1000

  assert.strictEqual(ev.type, 'chat')
  assert.strictEqual(ev.username, 'glitchxx0')
  assert.strictEqual(ev.message, 'hermes get me wood')
  assert.strictEqual(typeof ev.timestamp, 'number')
  assert.ok(ev.timestamp >= before - 1 && ev.timestamp <= after + 1,
    `timestamp ${ev.timestamp} outside [${before}, ${after}]`)
})

test("never relays the relay's own messages (no feedback loop)", async () => {
  const h = relayHarness({ username: 'hermes' })
  h.bot.emit('chat', 'hermes', 'on it')          // own message: suppressed
  h.bot.emit('chat', 'glitchxx0', 'thanks bot')  // someone else: relayed
  const ev = await h.nextEvent()
  assert.strictEqual(ev.username, 'glitchxx0')
  assert.strictEqual(ev.message, 'thanks bot')
  await new Promise((r) => setTimeout(r, 30))
  assert.deepStrictEqual(h.pendingEvents, [])
})

// --- outgoing say ---

test('a short say is sent in-game verbatim as one chat line', async () => {
  const h = relayHarness()
  h.send({ type: 'say', message: 'on it' })
  const calls = await h.waitForChats(1)
  assert.strictEqual(calls[0].msg, 'on it')
  assert.strictEqual(calls.length, 1)
})

test('a long message is split across multiple chat lines, none exceeding the limit', async () => {
  const h = relayHarness({ sendIntervalMs: 1, maxLen: 40 })
  const message = 'the quick brown fox jumps over the lazy dog and then keeps on running far away'
  h.send({ type: 'say', message })
  await h.waitForChats(2)
  await new Promise((r) => setTimeout(r, 30)) // let any extra lines drain
  const lines = h.bot.chatCalls.map((c) => c.msg)

  for (const line of lines) assert.ok(line.length <= 40, `line too long: ${JSON.stringify(line)}`)
  // Split on word boundaries: no word torn apart, no content lost.
  assert.strictEqual(lines.join(' '), message)
})

test('a word longer than the limit is hard-split rather than dropped or oversent', () => {
  const lines = splitChatMessage('a'.repeat(95), 40)
  assert.deepStrictEqual(lines, ['a'.repeat(40), 'a'.repeat(40), 'a'.repeat(15)])
})

test('newlines become separate chat lines and blank lines are skipped', async () => {
  const h = relayHarness({ sendIntervalMs: 1 })
  h.send({ type: 'say', message: 'first line\n\n  \nsecond line\r\nthird line' })
  const calls = await h.waitForChats(3)
  assert.deepStrictEqual(calls.map((c) => c.msg), ['first line', 'second line', 'third line'])
  // No chat line may contain a newline (the server rejects them).
  for (const c of calls) assert.ok(!/[\r\n]/.test(c.msg))
})

// --- rate limiting ---

test('multi-line sends preserve order and are spaced by the send interval', async () => {
  const interval = 40
  const h = relayHarness({ sendIntervalMs: interval })
  h.send({ type: 'say', message: 'one\ntwo\nthree' })
  const calls = await h.waitForChats(3)

  assert.deepStrictEqual(calls.map((c) => c.msg), ['one', 'two', 'three'])
  // Each consecutive pair must be separated by roughly the interval
  // (allow scheduling slack downward, but far more than zero).
  for (let i = 1; i < calls.length; i++) {
    const gap = calls[i].at - calls[i - 1].at
    assert.ok(gap >= interval - 15, `gap ${gap}ms between line ${i - 1} and ${i} is too small`)
  }
})

test('a say arriving mid-drain queues behind the previous message, still in order', async () => {
  const h = relayHarness({ sendIntervalMs: 20 })
  h.send({ type: 'say', message: 'alpha\nbeta' })
  h.send({ type: 'say', message: 'gamma' })
  const calls = await h.waitForChats(3)
  assert.deepStrictEqual(calls.map((c) => c.msg), ['alpha', 'beta', 'gamma'])
})

// --- stdin hardening ---

test('a malformed stdin line is logged to stderr and skipped; the next say still works', async () => {
  const h = relayHarness()
  h.sendRaw('this is not valid json\n')
  h.send({ type: 'say', message: 'still alive' })
  const calls = await h.waitForChats(1)
  assert.strictEqual(calls[0].msg, 'still alive')
  assert.ok(h.errLines.some((l) => l.includes('failed to parse')), `stderr was: ${JSON.stringify(h.errLines)}`)
})

test('an unknown message type is logged and skipped, never sent as chat', async () => {
  const h = relayHarness()
  h.send({ type: 'shout', message: 'nope' })
  h.send({ type: 'say', message: 'yes' })
  const calls = await h.waitForChats(1)
  assert.strictEqual(calls[0].msg, 'yes')
  assert.strictEqual(calls.length, 1)
  assert.ok(h.errLines.length >= 1)
})

test('a say with a missing or non-string message is skipped, not crashed on', async () => {
  const h = relayHarness()
  h.send({ type: 'say' })
  h.send({ type: 'say', message: 42 })
  h.send({ type: 'say', message: 'ok' })
  const calls = await h.waitForChats(1)
  assert.strictEqual(calls[0].msg, 'ok')
  assert.strictEqual(calls.length, 1)
})

// --- markdown flattening (safety net: the LLM is told to reply in plain
// text, but when markup slips through it must not be pasted into chat) ---

test('stray markdown is flattened before sending: fences, bold, backticks, bullets', async () => {
  const h = relayHarness({ sendIntervalMs: 1 })
  h.send({ type: 'say', message: 'I need:\n- **oak logs**\n- `crafting_table`\n```\ncraft stick\n```' })
  const calls = await h.waitForChats(4)
  assert.deepStrictEqual(calls.map((c) => c.msg), [
    'I need:',
    'oak logs',
    'crafting_table',
    'craft stick',
  ])
})

test('flattenMarkdown strips heading markers and paired asterisks but leaves underscores in item names alone', () => {
  assert.strictEqual(flattenMarkdown('## Plan'), 'Plan')
  assert.strictEqual(flattenMarkdown('get *two* **oak_log** now'), 'get two oak_log now')
  // Minecraft item names use single underscores mid-word; never touch them.
  assert.strictEqual(flattenMarkdown('mine iron_ore near spawn'), 'mine iron_ore near spawn')
})

// --- lifecycle ---

test('a kick emits an error event and invokes onFatal (parent restarts us)', async () => {
  let fatals = 0
  const h = relayHarness({ onFatal: () => { fatals += 1 } })
  h.bot.emit('kicked', 'spam')
  const ev = await h.nextEvent()
  assert.strictEqual(ev.type, 'error')
  assert.ok(ev.message.includes('kicked'))
  assert.strictEqual(fatals, 1)
})

test('a connection end emits an error event and invokes onFatal', async () => {
  let fatals = 0
  const h = relayHarness({ onFatal: () => { fatals += 1 } })
  h.bot.emit('end', 'socketClosed')
  const ev = await h.nextEvent()
  assert.strictEqual(ev.type, 'error')
  assert.strictEqual(fatals, 1)
})

// --- constants are sane and exported (the README documents them) ---

test('exported constants respect the protocol hard limits', () => {
  assert.ok(CHAT_MAX_LENGTH > 0 && CHAT_MAX_LENGTH <= 256)
  assert.ok(CHAT_SEND_INTERVAL_MS >= 500)
})
