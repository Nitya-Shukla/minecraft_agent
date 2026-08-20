// mc-leaf/index.mjs
import readline from 'node:readline'
import { pathToFileURL } from 'node:url'
import { makeBot } from './bot.mjs'
import * as primitives from './primitives.mjs'
import { createDaemon, resolveSocketPath } from './daemon.mjs'

// Wire newline-delimited JSON-RPC on `input`/`output` to primitive calls.
//
// Every request is dispatched WITHOUT awaiting the previous one, so multiple
// requests are in flight concurrently and responses may return out of order
// (each response carries the request's `id`, which is how the Python side
// demultiplexes). This is what makes Reflex preemption physically possible:
// an `abort` sent while a multi-second `move_to` is in flight is handled
// immediately instead of queueing behind it (spec section 4).
//
// Envelope (unchanged): request {id, method, params}; response {id, result}
// or {id, error}; one JSON object per line. A malformed line is logged to
// stderr and skipped -- it must never crash the process.
// `getBot` exists for daemon mode, where the bot is created only AFTER the
// socket is bound (so a spawn race is settled before any Minecraft login):
// connections accepted in that window must see the bot once it exists.
export function attachRpc({ bot, isReady, input, output, methods = primitives, getBot = () => bot }) {
  const rl = readline.createInterface({ input })

  async function dispatch(id, method, params) {
    try {
      const fn = methods[method]
      // Method existence is checked BEFORE readiness: a misspelled method
      // before spawn is a caller bug ("no such primitive"), not a "wait for
      // spawn" condition, and must be diagnosed as such.
      if (!fn) throw new Error('unknown_method')
      // A method marked `ungated` (daemon-mode `subscribe`) may run before
      // the bot has spawned: a client connects, subscribes, then waits for
      // the ready event. Everything else needs a live bot.
      if (!fn.ungated && !isReady()) throw new Error('bot_not_spawned')
      const result = await fn(getBot(), params || {})
      output.write(JSON.stringify({ id, result }) + '\n')
    } catch (err) {
      output.write(JSON.stringify({ id, error: err.message }) + '\n')
    }
  }

  rl.on('line', (line) => {
    if (!line.trim()) return
    let id, method, params
    try {
      ({ id, method, params } = JSON.parse(line))
    } catch (err) {
      console.error('mc-leaf: failed to parse input line:', err.message)
      return
    }
    // The protocol reserves id-less frames for server pushes. Answering an
    // id-less request would produce a frame with neither `id` nor `event`
    // (JSON.stringify drops an undefined id), which every client silently
    // discards -- reject it loudly here instead of emitting it.
    if (id === undefined) {
      console.error('mc-leaf: dropped request without an id (id-less frames are pushes only):', line)
      return
    }
    // Fire and forget: dispatch() has its own try/catch around everything it
    // does (including the write), so this floating promise cannot reject.
    dispatch(id, method, params)
  })

  return rl
}

// Only start a real bot when run as the entry point (`node index.mjs`), not
// when imported by unit tests.
//
// Two modes, one bot either way:
//   node index.mjs                     stdio JSON-RPC (unchanged): one client,
//                                      the parent process, on stdin/stdout.
//   node index.mjs --socket [<path>]   daemon: serve the same RPC to MULTIPLE
//                                      concurrent clients over a Unix domain
//                                      socket. MC_LEAF_SOCKET=<path> also
//                                      enables it; bare --socket (or the env
//                                      var in play with no flag) defaults to
//                                      ~/.mc-agent/leaf.sock.
// Daemon-mode startup. Order is load-bearing: the socket is bound BEFORE
// makeBot() opens the Minecraft connection. The bind is the arbiter of a
// spawn race (on a cold start both clients can spawn a daemon within the
// same second): the loser gets EADDRINUSE and exits having never begun a
// login, so it can never kick the winner's freshly-joined bot with a
// duplicate-username login. This is behaviour-compatible with clients:
// `subscribe` is ungated and every other method answers bot_not_spawned
// until the bot is ready.
export async function startDaemon({
  socketPath,
  makeBotFn = makeBot,
  onFatal = () => process.exit(1),
  installProcessHooks = false,
  log = (...args) => console.error(...args),
}) {
  let ready = false
  const daemon = createDaemon({ isReady: () => ready, socketPath, onFatal })
  if (installProcessHooks) {
    // Whatever kills the process, never leave the socket file behind
    // (cleanupSync only removes what this daemon still owns).
    process.on('exit', () => daemon.cleanupSync())
    process.on('SIGINT', () => process.exit(130))
    process.on('SIGTERM', () => process.exit(143))
  }
  await daemon.listen() // throws while NO bot exists yet, e.g. on a live socket
  log(`mc-leaf: daemon listening on ${socketPath}`)

  // Only the confirmed socket owner logs into Minecraft. The bot connects
  // ONCE, here, and outlives every client connection; makeBot exits the
  // process non-zero on disconnect/kick/error, and createDaemon additionally
  // disconnects clients and removes the socket file and pidfile on the way
  // down (clients own restart/backoff).
  const bot = makeBotFn()
  bot.once('spawn', () => { ready = true })
  daemon.attachBot(bot)
  return { daemon, bot }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href
if (isMain) {
  const socketPath = resolveSocketPath()
  if (socketPath) {
    startDaemon({ socketPath, installProcessHooks: true }).catch((err) => {
      // e.g. another live daemon owns the path: refuse loudly, exit non-zero.
      console.error(`mc-leaf: ${err.message}`)
      process.exit(1)
    })
  } else {
    const bot = makeBot()
    let ready = false
    bot.once('spawn', () => { ready = true })
    attachRpc({ bot, isReady: () => ready, input: process.stdin, output: process.stdout })
  }
}
