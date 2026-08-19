// mc-leaf/index.mjs
import readline from 'node:readline'
import { pathToFileURL } from 'node:url'
import { makeBot } from './bot.mjs'
import * as primitives from './primitives.mjs'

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
export function attachRpc({ bot, isReady, input, output, methods = primitives }) {
  const rl = readline.createInterface({ input })

  async function dispatch(id, method, params) {
    try {
      if (!isReady()) throw new Error('bot_not_spawned')
      const fn = methods[method]
      if (!fn) throw new Error('unknown_method')
      const result = await fn(bot, params || {})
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
    // Fire and forget: dispatch() has its own try/catch around everything it
    // does (including the write), so this floating promise cannot reject.
    dispatch(id, method, params)
  })

  return rl
}

// Only start a real bot when run as the entry point (`node index.mjs`), not
// when imported by unit tests.
const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href
if (isMain) {
  const bot = makeBot()
  let ready = false
  bot.once('spawn', () => { ready = true })
  attachRpc({ bot, isReady: () => ready, input: process.stdin, output: process.stdout })
}
