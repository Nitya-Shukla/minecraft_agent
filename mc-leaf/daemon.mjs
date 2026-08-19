// mc-leaf/daemon.mjs
//
// Daemon (socket) mode: ONE mineflayer bot, shared by several local clients
// over a Unix domain socket. This is what lets a single player both act (the
// MCP server drives primitives) and talk (the chat plugin subscribes to chat
// and calls say) -- the bot outlives any individual client connection.
//
// Framing is newline-delimited JSON both directions, identical to stdio mode:
//   client -> server: {"id":N,"method":"<primitive>","params":{...}}
//                     {"id":N,"method":"subscribe","params":{"events":["chat"]}}
//   server -> client: {"id":N,"result":...} | {"id":N,"error":...}   (responses)
//                     {"event":"ready","username":"..."}             (push)
//                     {"event":"chat","username","message","timestamp"} (push,
//                      subscribers only, never the bot's own lines)
// Pushes carry NO `id` and always have an `event` key, so a client
// discriminates on key presence alone. Request ids are per-connection.
//
// Lifecycle: the bot connects once when the daemon starts and survives all
// clients disconnecting. On bot disconnect/kick/error the daemon exits
// non-zero (clients own restart/backoff), same contract as bot.mjs. The
// socket file is removed on exit; a stale file (nothing listening) is taken
// over at startup, but a LIVE daemon on the path makes startup fail loudly.
import net from 'node:net'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import * as primitives from './primitives.mjs'
import { attachRpc } from './index.mjs'

export const DEFAULT_SOCKET_PATH = path.join(os.homedir(), '.mc-agent', 'leaf.sock')

// Events a client may subscribe to. Only chat exists today; unknown names in
// a subscribe are ignored (the response lists what was actually accepted) so
// old daemons and newer clients stay compatible.
const KNOWN_EVENTS = new Set(['chat'])

// Decide the socket path from CLI/env: `--socket <path>` wins, a bare
// `--socket` means the default path, else MC_LEAF_SOCKET, else null -- which
// means stdio mode (the existing behaviour of `node index.mjs`).
export function resolveSocketPath(argv = process.argv.slice(2), env = process.env) {
  const i = argv.indexOf('--socket')
  if (i !== -1) {
    const next = argv[i + 1]
    return next && !next.startsWith('--') ? next : DEFAULT_SOCKET_PATH
  }
  if (env.MC_LEAF_SOCKET) return env.MC_LEAF_SOCKET
  return null
}

export function createDaemon({
  bot,
  isReady,
  socketPath,
  methods = primitives,
  onFatal = () => {},
  log = (...args) => console.error('mc-leaf:', ...args),
}) {
  const clients = new Set() // { socket, subs: Set<eventName> }

  // A write to a client that vanished mid-request must be swallowed, never
  // thrown or crashed on -- one client's death cannot disturb the others.
  const pushTo = (conn, obj) => {
    // socket.write can also THROW synchronously (EPIPE) on a socket that has
    // not yet marked itself destroyed; swallow that the same way.
    try {
      if (conn.socket.destroyed || !conn.socket.writable) return
      conn.socket.write(JSON.stringify(obj) + '\n')
    } catch {}
  }
  const broadcast = (obj, filter = () => true) => {
    for (const conn of clients) if (filter(conn)) pushTo(conn, obj)
  }

  const server = net.createServer((socket) => {
    const conn = { socket, subs: new Set() }
    clients.add(conn)
    socket.on('error', () => {}) // ECONNRESET/EPIPE from a dying client is routine
    socket.on('close', () => clients.delete(conn))

    // subscribe is per-connection state, so it is injected here rather than
    // living in primitives.mjs. `ungated` lets a client subscribe before the
    // bot has spawned (it connects, subscribes, then waits for ready).
    const subscribe = async (_bot, params = {}) => {
      const requested = Array.isArray(params.events) ? params.events : []
      const accepted = requested.filter((e) => KNOWN_EVENTS.has(e))
      for (const e of accepted) conn.subs.add(e)
      return { subscribed: accepted }
    }
    subscribe.ungated = true

    // Same dispatch as stdio mode (concurrent, out-of-order responses), one
    // instance per connection so request ids are naturally per-connection.
    const rl = attachRpc({
      bot,
      isReady,
      input: socket,
      output: { write: (s) => { try { if (!socket.destroyed && socket.writable) socket.write(s) } catch {} } },
      methods: { ...methods, subscribe },
    })
    // readline RE-EMITS its input stream's errors on the Interface itself,
    // and an unhandled 'error' event throws -- so a client dying mid-line
    // (ECONNRESET/EPIPE) would take down the whole daemon without this.
    rl.on('error', () => {})

    if (isReady()) pushTo(conn, { event: 'ready', username: bot.username })
  })
  server.on('error', () => {}) // post-listen errors must not crash the daemon

  // ready: to each client on connect when already spawned (above), otherwise
  // broadcast once at first spawn. mineflayer re-emits spawn on
  // respawn-after-death; that must not produce a second ready.
  let announced = isReady()
  bot.on('spawn', () => {
    if (announced) return
    announced = true
    broadcast({ event: 'ready', username: bot.username })
  })

  // chat: pushed only to subscribers, never the bot's own lines (a client
  // would feed them back to the LLM and the loop would chat with itself).
  bot.on('chat', (username, message) => {
    if (username === bot.username) return
    broadcast(
      { event: 'chat', username, message, timestamp: Date.now() / 1000 },
      (conn) => conn.subs.has('chat')
    )
  })

  const unlinkSocket = () => { try { fs.unlinkSync(socketPath) } catch {} }

  // Bot death kills the daemon: disconnect every client (they see EOF and own
  // the restart/backoff), stop listening, remove the socket file, then hand
  // control to onFatal -- process.exit(1) in production, same as bot.mjs.
  // In daemon mode makeBot's own exit-on-death wiring usually fires first;
  // this path guarantees the contract regardless of handler order.
  let dead = false
  const fatal = (why) => {
    if (dead) return
    dead = true
    log('bot fatal:', why)
    for (const conn of clients) conn.socket.destroy()
    server.close()
    unlinkSocket()
    onFatal(why)
  }
  bot.on('kicked', (reason) => fatal(`kicked: ${JSON.stringify(reason)}`))
  bot.on('end', (reason) => fatal(`disconnected: ${reason}`))
  bot.on('error', (err) => fatal(`connection error: ${err.message}`))

  const bindOnce = () =>
    new Promise((resolve, reject) => {
      const onError = (err) => reject(err)
      server.once('error', onError)
      server.listen(socketPath, () => {
        server.off('error', onError)
        resolve()
      })
    })

  // Is anything actually listening on the path? Distinguishes a live daemon
  // (connect succeeds -> refuse to start) from a stale file left by a crash
  // (connect fails -> remove it and bind).
  const somethingListening = () =>
    new Promise((resolve) => {
      const probe = net.connect(socketPath)
      probe.once('connect', () => { probe.destroy(); resolve(true) })
      probe.once('error', () => resolve(false))
    })

  async function listen() {
    fs.mkdirSync(path.dirname(socketPath), { recursive: true })
    try {
      await bindOnce()
    } catch (err) {
      if (err.code !== 'EADDRINUSE') throw err
      if (await somethingListening()) {
        throw new Error(
          `socket ${socketPath} is in use: another mc-leaf daemon is already listening`
        )
      }
      unlinkSocket() // stale leftover: nothing is listening, take the path over
      await bindOnce()
    }
  }

  function close() {
    return new Promise((resolve) => {
      for (const conn of clients) conn.socket.destroy()
      server.close(() => resolve())
      unlinkSocket()
    })
  }

  // For process-exit hooks, where nothing async can run any more.
  function cleanupSync() {
    for (const conn of clients) conn.socket.destroy()
    unlinkSocket()
  }

  return { server, listen, close, cleanupSync }
}
