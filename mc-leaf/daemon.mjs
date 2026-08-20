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
// Lifecycle: in production (index.mjs startDaemon) the socket is bound FIRST
// and the bot connects only afterwards, so a spawn race is settled before
// any Minecraft login begins -- a race loser that had already started a
// duplicate-username login would kick the winner's freshly-joined bot. The
// bot then survives all clients disconnecting. On bot disconnect/kick/error
// the daemon exits non-zero (clients own restart/backoff), same contract as
// bot.mjs. The socket file and pidfile are removed on exit; a stale file
// (nothing listening) is taken over at startup, but a LIVE daemon on the
// path makes startup fail loudly.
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

// The bot may be attached at construction (tests, stdio-style wiring) or
// later via attachBot() (production: bind the socket first, log in after).
export function createDaemon({
  bot = null,
  isReady,
  socketPath,
  methods = primitives,
  onFatal = () => {},
  log = (...args) => console.error('mc-leaf:', ...args),
}) {
  let currentBot = null
  const clients = new Set() // { socket, subs: Set<eventName> }
  const pidPath = socketPath + '.pid'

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
    // getBot (not a captured value): a connection accepted in the window
    // between bind and attachBot() must see the bot once it exists.
    const rl = attachRpc({
      bot: currentBot,
      getBot: () => currentBot,
      isReady,
      input: socket,
      output: { write: (s) => { try { if (!socket.destroyed && socket.writable) socket.write(s) } catch {} } },
      methods: { ...methods, subscribe },
    })
    // readline RE-EMITS its input stream's errors on the Interface itself,
    // and an unhandled 'error' event throws -- so a client dying mid-line
    // (ECONNRESET/EPIPE) would take down the whole daemon without this.
    rl.on('error', () => {})

    if (isReady() && currentBot) pushTo(conn, { event: 'ready', username: currentBot.username })
  })
  server.on('error', () => {}) // post-listen errors must not crash the daemon

  // --- ownership: never unlink a path you no longer own ---
  // Another daemon may legitimately take the path over (e.g. after this one
  // is wedged and killed, or lost a race it did not notice losing). Unlinking
  // by path regardless of ownership would then orphan the CURRENT owner:
  // record the inode we bound and skip the unlink when the path's inode
  // differs. Same rule for the pidfile, by comparing its pid to our own.
  // (stat-then-unlink is itself a tiny window; the takeover lock below makes
  // a concurrent takeover during cleanup effectively impossible.)
  let boundIno = null
  const ownsSocketPath = () => {
    if (boundIno === null) return false // never bound: nothing here is ours
    try { return fs.statSync(socketPath).ino === boundIno } catch { return false }
  }
  const unlinkSocket = () => {
    if (!ownsSocketPath()) return
    try { fs.unlinkSync(socketPath) } catch {}
  }
  const unlinkPidfile = () => {
    if (boundIno === null) return
    try {
      if (Number.parseInt(fs.readFileSync(pidPath, 'utf8'), 10) === process.pid) fs.unlinkSync(pidPath)
    } catch {}
  }

  // Node itself unlinks a pipe server's bound path -- synchronously, inside
  // handle.close(), by NAME, regardless of who owns the path by then. So a
  // bare server.close() after a takeover would delete the current owner's
  // socket. When we no longer own the path, shield whatever is there across
  // the close (rename away, close, rename back).
  const closeServer = (cb) => {
    let shield = null
    // Only a server that actually listened can unlink anything on close; a
    // race loser that never bound must not disturb the winner's live socket
    // even for the instant a shield-rename would take.
    if (server.listening && !ownsSocketPath() && fs.existsSync(socketPath)) {
      shield = `${socketPath}.shield.${process.pid}`
      try { fs.renameSync(socketPath, shield) } catch { shield = null }
    }
    try {
      server.close(cb)
    } finally {
      if (shield) { try { fs.renameSync(shield, socketPath) } catch {} }
    }
  }

  // --- takeover lock: serialise probe -> unlink -> bind ---
  // Two daemons racing over a stale socket file could otherwise interleave
  // that sequence (both probe nothing-listening, both unlink, both bind),
  // with the second unlink silently removing the first daemon's just-bound
  // socket. The lock is a Linux abstract-namespace socket (leading NUL):
  // bind is atomic and exclusive, and the kernel releases it on ANY process
  // death, so a crashed daemon can never wedge the next one. It is held for
  // the daemon's lifetime: while held, the socket path can only change hands
  // through this daemon's own cleanup. On platforms without abstract sockets
  // we log and proceed unlocked (the inode ownership guard still applies).
  let lockServer = null
  const acquireLock = () =>
    new Promise((resolve, reject) => {
      const s = net.createServer()
      s.on('error', () => {}) // never crash the daemon post-acquire
      s.once('error', (err) => {
        if (err.code === 'EADDRINUSE') {
          reject(new Error(
            `socket ${socketPath} is in use: another mc-leaf daemon is starting or already listening`
          ))
        } else {
          log(`takeover lock unavailable (${err.code}); continuing without it`)
          resolve()
        }
      })
      s.listen(`\0mc-leaf${socketPath}.lock`, () => {
        lockServer = s
        s.unref()
        resolve()
      })
    })
  const releaseLock = () =>
    new Promise((resolve) => {
      if (!lockServer) return resolve()
      const s = lockServer
      lockServer = null
      s.close(() => resolve())
    })

  const attachBot = (b) => {
    currentBot = b
    // ready: to each client on connect when already spawned (in the
    // connection handler), otherwise broadcast once at first spawn.
    // mineflayer re-emits spawn on respawn-after-death; that must not
    // produce a second ready.
    let announced = isReady()
    b.on('spawn', () => {
      if (announced) return
      announced = true
      broadcast({ event: 'ready', username: b.username })
    })

    // chat: pushed only to subscribers, never the bot's own lines (a client
    // would feed them back to the LLM and the loop would chat with itself).
    b.on('chat', (username, message) => {
      if (username === b.username) return
      broadcast(
        { event: 'chat', username, message, timestamp: Date.now() / 1000 },
        (conn) => conn.subs.has('chat')
      )
    })

    // Bot death kills the daemon (see fatal below).
    b.on('kicked', (reason) => fatal(`kicked: ${JSON.stringify(reason)}`))
    b.on('end', (reason) => fatal(`disconnected: ${reason}`))
    b.on('error', (err) => fatal(`connection error: ${err.message}`))
  }
  if (bot) attachBot(bot)

  // Bot death kills the daemon: disconnect every client (they see EOF and own
  // the restart/backoff), stop listening, remove the socket file and pidfile
  // (if still ours), then hand control to onFatal -- process.exit(1) in
  // production, same as bot.mjs. In daemon mode makeBot's own exit-on-death
  // wiring usually fires first; this path guarantees the contract regardless
  // of handler order.
  let dead = false
  const fatal = (why) => {
    if (dead) return
    dead = true
    log('bot fatal:', why)
    for (const conn of clients) conn.socket.destroy()
    unlinkPidfile()
    unlinkSocket()
    closeServer()
    releaseLock()
    onFatal(why)
  }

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
  // (connect fails -> remove it and bind). Kept even with the takeover lock:
  // a daemon from before the lock existed holds only the socket, not the lock.
  const somethingListening = () =>
    new Promise((resolve) => {
      const probe = net.connect(socketPath)
      probe.once('connect', () => { probe.destroy(); resolve(true) })
      probe.once('error', () => resolve(false))
    })

  async function listen() {
    fs.mkdirSync(path.dirname(socketPath), { recursive: true })
    await acquireLock()
    try {
      try {
        await bindOnce()
      } catch (err) {
        if (err.code !== 'EADDRINUSE') throw err
        if (await somethingListening()) {
          throw new Error(
            `socket ${socketPath} is in use: another mc-leaf daemon is already listening`
          )
        }
        // Provably stale: we hold the takeover lock and nothing answered the
        // probe, so this leftover cannot be (or become) a live daemon's socket.
        try { fs.unlinkSync(socketPath) } catch {}
        await bindOnce()
      }
      boundIno = fs.statSync(socketPath).ino
      // The pidfile is the kill switch for a WEDGED daemon (accepts
      // connections, answers nothing): any client can read the pid and
      // SIGKILL it. Written only after a successful bind, removed by the
      // same cleanup paths as the socket.
      fs.writeFileSync(pidPath, `${process.pid}\n`)
    } catch (err) {
      await releaseLock()
      throw err
    }
  }

  function close() {
    return new Promise((resolve) => {
      for (const conn of clients) conn.socket.destroy()
      unlinkPidfile()
      unlinkSocket()
      // The lock is released only after the server is fully closed, so the
      // path cannot change hands mid-close.
      closeServer(() => releaseLock().then(resolve))
    })
  }

  // For process-exit hooks, where nothing async can run any more.
  function cleanupSync() {
    for (const conn of clients) conn.socket.destroy()
    if (lockServer) { try { lockServer.close() } catch {} lockServer = null }
    unlinkPidfile()
    unlinkSocket()
  }

  return { server, listen, close, cleanupSync, attachBot }
}
