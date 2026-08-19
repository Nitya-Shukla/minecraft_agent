// mc-leaf/test/daemon.unit.test.mjs
//
// Daemon-mode tests: the JSON-RPC surface served over a REAL Unix domain
// socket to multiple concurrent clients, driven by a stub bot (no Minecraft
// server). This is the shared-bot architecture: the MCP server and the chat
// plugin both connect to one daemon owning one bot, so the tests here are
// exactly the multi-client guarantees the Python side codes against --
// per-connection request ids, subscription-scoped chat pushes, a client
// disconnect never disturbing others, stale-socket takeover, and refusal
// when a live daemon already owns the path.
import { test } from 'node:test'
import assert from 'node:assert'
import { EventEmitter } from 'node:events'
import net from 'node:net'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import readline from 'node:readline'
import { createDaemon, resolveSocketPath, DEFAULT_SOCKET_PATH } from '../daemon.mjs'

// Unix socket paths are limited to ~108 bytes, so sockets live in a short
// mkdtemp under os.tmpdir(), never under a deep repo path.
const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'mcleaf-'))
let seq = 0
const freshSocketPath = () => path.join(tmpDir, `s${++seq}.sock`)

// A stub mineflayer bot: an EventEmitter with a username and a recording
// chat() -- the only surface the daemon and say() touch.
function stubBot({ username = 'mc_agent' } = {}) {
  const bot = new EventEmitter()
  bot.username = username
  bot.chatCalls = []
  bot.chat = (msg) => bot.chatCalls.push(msg)
  return bot
}

// A test client on the daemon socket. Splits incoming lines into responses
// (have `id`) and events (have `event`) exactly as the protocol tells real
// clients to discriminate: on key presence alone.
function connectClient(socketPath) {
  return new Promise((resolve, reject) => {
    const socket = net.connect(socketPath)
    socket.once('error', reject)
    socket.once('connect', () => {
      const responses = []
      const events = []
      const waiters = [] // { kind, resolve }
      readline.createInterface({ input: socket }).on('line', (line) => {
        const msg = JSON.parse(line)
        const kind = 'event' in msg ? 'event' : 'response'
        const i = waiters.findIndex((w) => w.kind === kind)
        if (i !== -1) waiters.splice(i, 1)[0].resolve(msg)
        else (kind === 'event' ? events : responses).push(msg)
      })
      const next = (kind, timeoutMs) =>
        new Promise((res, rej) => {
          const box = kind === 'event' ? events : responses
          if (box.length) return res(box.shift())
          waiters.push({ kind, resolve: res })
          setTimeout(() => rej(new Error(`timed out waiting for a ${kind}`)), timeoutMs)
        })
      resolve({
        socket,
        send: (msg) => socket.write(JSON.stringify(msg) + '\n'),
        sendRaw: (s) => socket.write(s),
        nextResponse: (timeoutMs = 2000) => next('response', timeoutMs),
        nextEvent: (timeoutMs = 2000) => next('event', timeoutMs),
        pendingEvents: events,
        end: () => socket.destroy(),
      })
    })
  })
}

// Spin up a daemon on a fresh socket; tests get { bot, socketPath, daemon }.
async function daemonHarness({ ready = true, username = 'mc_agent', methods, onFatal } = {}) {
  const bot = stubBot({ username })
  let isReadyFlag = ready
  const socketPath = freshSocketPath()
  const daemon = createDaemon({
    bot,
    isReady: () => isReadyFlag,
    socketPath,
    ...(methods ? { methods } : {}),
    ...(onFatal ? { onFatal } : {}),
  })
  await daemon.listen()
  return { bot, socketPath, daemon, setReady: (v) => { isReadyFlag = v } }
}

const settle = (ms = 50) => new Promise((r) => setTimeout(r, ms))

// --- basic RPC over the socket ---

test('a primitive call over the socket gets the normal {id, result} envelope', async () => {
  const h = await daemonHarness({ methods: { ping: async () => ({ pong: true }) } })
  const c = await connectClient(h.socketPath)
  c.send({ id: 1, method: 'ping', params: {} })
  // The ready event (bot already spawned) arrives too; responses and events
  // are demultiplexed by key presence, so order between them is irrelevant.
  assert.deepStrictEqual(await c.nextResponse(), { id: 1, result: { pong: true } })
  c.end()
  await h.daemon.close()
})

test('a malformed line over the socket is skipped; the next request on the same connection works', async () => {
  const h = await daemonHarness({ methods: { ping: async () => ({ pong: true }) } })
  const c = await connectClient(h.socketPath)
  c.sendRaw('this is not valid json\n')
  c.send({ id: 7, method: 'ping', params: {} })
  assert.deepStrictEqual(await c.nextResponse(), { id: 7, result: { pong: true } })
  c.end()
  await h.daemon.close()
})

test('before spawn, primitives error bot_not_spawned but subscribe still works', async () => {
  const h = await daemonHarness({ ready: false, methods: { ping: async () => ({ pong: true }) } })
  const c = await connectClient(h.socketPath)
  c.send({ id: 1, method: 'ping', params: {} })
  assert.deepStrictEqual(await c.nextResponse(), { id: 1, error: 'bot_not_spawned' })
  c.send({ id: 2, method: 'subscribe', params: { events: ['chat'] } })
  assert.deepStrictEqual(await c.nextResponse(), { id: 2, result: { subscribed: ['chat'] } })
  c.end()
  await h.daemon.close()
})

// --- multiple concurrent clients ---

test('two clients interleave: a slow request on one never blocks the other, and equal ids stay per-connection', async () => {
  let releaseSlow
  const methods = {
    slow: () => new Promise((resolve) => { releaseSlow = () => resolve({ done: 'slow' }) }),
    fast: async () => ({ done: 'fast' }),
  }
  const h = await daemonHarness({ methods })
  const a = await connectClient(h.socketPath)
  const b = await connectClient(h.socketPath)

  // BOTH clients use id 1 -- ids are per-connection, each must get its own answer.
  a.send({ id: 1, method: 'slow', params: {} })
  await settle(20) // ensure slow is genuinely in flight first
  b.send({ id: 1, method: 'fast', params: {} })

  // B completes while A's request is still in flight.
  assert.deepStrictEqual(await b.nextResponse(), { id: 1, result: { done: 'fast' } })
  releaseSlow()
  assert.deepStrictEqual(await a.nextResponse(), { id: 1, result: { done: 'slow' } })
  a.end(); b.end()
  await h.daemon.close()
})

test('a client disconnecting mid-request does not disturb the other client or the daemon', async () => {
  let releaseSlow
  const methods = {
    slow: () => new Promise((resolve) => { releaseSlow = () => resolve({ done: 'slow' }) }),
    ping: async () => ({ pong: true }),
  }
  const h = await daemonHarness({ methods })
  const a = await connectClient(h.socketPath)
  const b = await connectClient(h.socketPath)

  a.send({ id: 1, method: 'slow', params: {} })
  await settle(20)
  a.end() // vanish with the request still in flight
  releaseSlow() // response write lands on a dead socket: must be swallowed

  await settle(20)
  b.send({ id: 5, method: 'ping', params: {} })
  assert.deepStrictEqual(await b.nextResponse(), { id: 5, result: { pong: true } })
  b.end()
  await h.daemon.close()
})

// --- ready event ---

test('a client connecting to an already-spawned bot receives ready immediately', async () => {
  const h = await daemonHarness({ ready: true, username: 'mc_agent' })
  const c = await connectClient(h.socketPath)
  assert.deepStrictEqual(await c.nextEvent(), { event: 'ready', username: 'mc_agent' })
  c.end()
  await h.daemon.close()
})

test('when the bot spawns, ready is broadcast once to all connected clients', async () => {
  const h = await daemonHarness({ ready: false })
  const a = await connectClient(h.socketPath)
  const b = await connectClient(h.socketPath)
  await settle(20)
  assert.deepStrictEqual(a.pendingEvents, []) // nothing before spawn

  h.setReady(true)
  h.bot.emit('spawn')
  assert.deepStrictEqual(await a.nextEvent(), { event: 'ready', username: 'mc_agent' })
  assert.deepStrictEqual(await b.nextEvent(), { event: 'ready', username: 'mc_agent' })

  // mineflayer re-emits spawn on respawn-after-death: no second ready.
  h.bot.emit('spawn')
  await settle(30)
  assert.deepStrictEqual(a.pendingEvents, [])
  assert.deepStrictEqual(b.pendingEvents, [])
  a.end(); b.end()
  await h.daemon.close()
})

// --- chat pushes and subscriptions ---

test('chat is pushed (with a float epoch timestamp) to subscribed clients only', async () => {
  const h = await daemonHarness()
  const sub = await connectClient(h.socketPath)
  const unsub = await connectClient(h.socketPath)
  await sub.nextEvent() // drain ready
  await unsub.nextEvent()

  sub.send({ id: 1, method: 'subscribe', params: { events: ['chat'] } })
  assert.deepStrictEqual(await sub.nextResponse(), { id: 1, result: { subscribed: ['chat'] } })

  const before = Date.now() / 1000
  h.bot.emit('chat', 'glitchxx0', 'hermes get me wood')
  const ev = await sub.nextEvent()
  const after = Date.now() / 1000

  assert.strictEqual(ev.event, 'chat')
  assert.strictEqual(ev.username, 'glitchxx0')
  assert.strictEqual(ev.message, 'hermes get me wood')
  assert.strictEqual(typeof ev.timestamp, 'number')
  assert.ok(ev.timestamp >= before - 1 && ev.timestamp <= after + 1,
    `timestamp ${ev.timestamp} outside [${before}, ${after}]`)
  assert.ok(!('id' in ev), 'pushes must carry no id')

  await settle(30)
  assert.deepStrictEqual(unsub.pendingEvents, [], 'unsubscribed client must get no chat push')
  sub.end(); unsub.end()
  await h.daemon.close()
})

test("the bot's own chat lines are never pushed (no feedback loop)", async () => {
  const h = await daemonHarness({ username: 'mc_agent' })
  const c = await connectClient(h.socketPath)
  await c.nextEvent() // ready
  c.send({ id: 1, method: 'subscribe', params: { events: ['chat'] } })
  await c.nextResponse()

  h.bot.emit('chat', 'mc_agent', 'on it')       // own message: suppressed
  h.bot.emit('chat', 'glitchxx0', 'thanks bot') // someone else: pushed
  const ev = await c.nextEvent()
  assert.strictEqual(ev.username, 'glitchxx0')
  assert.strictEqual(ev.message, 'thanks bot')
  await settle(30)
  assert.deepStrictEqual(c.pendingEvents, [])
  c.end()
  await h.daemon.close()
})

test('subscribe ignores unknown event names and reports only what it accepted', async () => {
  const h = await daemonHarness()
  const c = await connectClient(h.socketPath)
  await c.nextEvent()
  c.send({ id: 1, method: 'subscribe', params: { events: ['chat', 'weather'] } })
  assert.deepStrictEqual(await c.nextResponse(), { id: 1, result: { subscribed: ['chat'] } })
  c.end()
  await h.daemon.close()
})

// --- say over the daemon: the one bot both acts and talks ---

test('say over the socket queues chat lines on the shared bot and answers {queued}', async () => {
  const h = await daemonHarness() // default methods: the real primitives, including say
  const c = await connectClient(h.socketPath)
  await c.nextEvent()
  c.send({ id: 3, method: 'say', params: { message: 'on it' } })
  assert.deepStrictEqual(await c.nextResponse(), { id: 3, result: { queued: 1 } })
  await settle(30)
  assert.deepStrictEqual(h.bot.chatCalls, ['on it'])
  c.end()
  await h.daemon.close()
})

// --- socket file lifecycle ---

test('a stale socket file (nothing listening) is removed and the path is bound', async () => {
  const socketPath = freshSocketPath()
  fs.writeFileSync(socketPath, '') // simulate a leftover from a crashed daemon
  const daemon = createDaemon({ bot: stubBot(), isReady: () => true, socketPath })
  await daemon.listen()
  const c = await connectClient(socketPath) // really listening now
  assert.deepStrictEqual(await c.nextEvent(), { event: 'ready', username: 'mc_agent' })
  c.end()
  await daemon.close()
})

test('when a live daemon already owns the path, a second daemon refuses to start and the first survives', async () => {
  const h = await daemonHarness()
  const second = createDaemon({ bot: stubBot(), isReady: () => true, socketPath: h.socketPath })
  await assert.rejects(() => second.listen(), /already|in use/i)

  // The first daemon is undisturbed by the probe.
  const c = await connectClient(h.socketPath)
  assert.deepStrictEqual(await c.nextEvent(), { event: 'ready', username: 'mc_agent' })
  c.end()
  await h.daemon.close()
})

test('close() removes the socket file', async () => {
  const h = await daemonHarness()
  assert.ok(fs.existsSync(h.socketPath))
  await h.daemon.close()
  assert.ok(!fs.existsSync(h.socketPath))
})

// --- bot death: the daemon dies with it, clients see EOF, no zombie ---
// (in production makeBot() exits the process non-zero on end/kicked/error;
// createDaemon wires the same events to onFatal so the contract is testable
// and holds even if handler wiring changes)

test('a bot kick invokes onFatal, disconnects clients and removes the socket file', async () => {
  let fatals = 0
  const h = await daemonHarness({ onFatal: () => { fatals += 1 } })
  const c = await connectClient(h.socketPath)
  await c.nextEvent()
  const eof = new Promise((r) => c.socket.once('close', r))
  h.bot.emit('kicked', 'spam')
  await eof
  assert.strictEqual(fatals, 1)
  assert.ok(!fs.existsSync(h.socketPath))
})

test('a connection end invokes onFatal exactly once even when end and error both fire', async () => {
  let fatals = 0
  const h = await daemonHarness({ onFatal: () => { fatals += 1 } })
  h.bot.emit('end', 'socketClosed')
  h.bot.emit('error', new Error('read ECONNRESET'))
  await settle(20)
  assert.strictEqual(fatals, 1)
  assert.ok(!fs.existsSync(h.socketPath))
})

// --- CLI / env resolution (node index.mjs --socket <path>, MC_LEAF_SOCKET) ---

test('resolveSocketPath: --socket <path> wins over the env; --socket alone means the default path', () => {
  assert.strictEqual(resolveSocketPath(['--socket', '/tmp/x.sock'], { MC_LEAF_SOCKET: '/tmp/env.sock' }), '/tmp/x.sock')
  assert.strictEqual(resolveSocketPath(['--socket'], {}), DEFAULT_SOCKET_PATH)
})

test('resolveSocketPath: MC_LEAF_SOCKET alone enables daemon mode; nothing set means stdio mode (null)', () => {
  assert.strictEqual(resolveSocketPath([], { MC_LEAF_SOCKET: '/tmp/env.sock' }), '/tmp/env.sock')
  assert.strictEqual(resolveSocketPath([], {}), null)
})

test('the default socket path is ~/.mc-agent/leaf.sock', () => {
  assert.strictEqual(DEFAULT_SOCKET_PATH, path.join(os.homedir(), '.mc-agent', 'leaf.sock'))
})
