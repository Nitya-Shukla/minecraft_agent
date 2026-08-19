// mc-leaf/chat_relay.mjs
//
// Standalone Minecraft chat relay for the Hermes messaging-platform plugin.
// NOT part of the JSON-RPC primitive surface (index.mjs) -- this is a second,
// separate player connection (one account cannot hold two), whose only job is
// to bridge in-game chat to newline-delimited JSON on stdio:
//
//   stdout (events, one JSON object per line):
//     {"type":"ready","username":"hermes"}                       once, on spawn
//     {"type":"chat","username":"...","message":"...","timestamp":<float epoch s>}
//     {"type":"error","message":"..."}                           then exit non-zero
//   stdin (commands, one JSON object per line):
//     {"type":"say","message":"..."}
//
// Nothing but protocol JSON is ever written to stdout; logs go to stderr.
// On disconnect/kick/error the process exits non-zero so the parent can
// restart it with its own backoff -- the same lifecycle contract as bot.mjs
// (a dead connection is a dead process, never a zombie).
//
// Run: node chat_relay.mjs
// Env: MC_HOST (default 127.0.0.1), MC_PORT (25565), MC_USERNAME (hermes).
import readline from 'node:readline'
import { pathToFileURL } from 'node:url'
import { createBot } from 'mineflayer'

// Vanilla/Paper rejects chat packets over 256 chars; stay under with margin
// so a stray suffix can never push a line over the wire limit.
export const CHAT_MAX_LENGTH = 250
// Paper's spam detector kicks clients that chat too fast (vanilla allows a
// burst of ~20 then kicks). One line per second is unambiguously safe, keeps
// multi-line replies readable, and long replies are the rare case anyway (the
// LLM is prompted to answer short and single-line; splitting is a safety net).
export const CHAT_SEND_INTERVAL_MS = 1000

// Flatten stray markdown into plain text. Chat renders no markup, so fences,
// bold markers and bullet dashes are pure noise there. Deliberately
// conservative: only unambiguous markdown syntax is touched -- single
// underscores are left alone because Minecraft identifiers (oak_log,
// iron_ore) depend on them.
export function flattenMarkdown(text) {
  return text
    .split('\n')
    .filter((line) => !/^\s*(```|~~~)/.test(line)) // drop fence lines, keep their content
    .map((line) => line
      .replace(/^\s{0,3}#{1,6}\s+/, '')            // heading markers
      .replace(/^\s*[-*+]\s+/, '')                 // bullet markers
      .replace(/\*\*([^*]+)\*\*/g, '$1')           // **bold**
      .replace(/\*([^*]+)\*/g, '$1')               // *italic*
      .replace(/`([^`]+)`/g, '$1'))                // `inline code`
    .join('\n')
}

// Split a message into chat-safe lines: newlines become separate lines
// (the server rejects embedded newlines), blank lines are dropped, and any
// line over maxLen is split on the last space before the limit -- or hard-cut
// when a single word exceeds it.
export function splitChatMessage(message, maxLen = CHAT_MAX_LENGTH) {
  const lines = []
  for (const rawLine of message.replace(/\r\n?/g, '\n').split('\n')) {
    let line = rawLine.trim()
    if (!line) continue
    while (line.length > maxLen) {
      let cut = line.lastIndexOf(' ', maxLen)
      if (cut <= 0) cut = maxLen // one unbreakable word: hard split
      lines.push(line.slice(0, cut).trimEnd())
      line = line.slice(cut).trimStart()
    }
    if (line) lines.push(line)
  }
  return lines
}

// Wire a mineflayer bot to the stdio event-stream protocol. Everything is
// injectable so unit tests can drive it with a stub bot and in-memory
// streams, exactly as index.mjs exposes attachRpc.
export function createRelay({
  bot,
  input,
  output,
  errput = process.stderr,
  sendIntervalMs = CHAT_SEND_INTERVAL_MS,
  maxLen = CHAT_MAX_LENGTH,
  onFatal = () => {},
}) {
  const emit = (event) => output.write(JSON.stringify(event) + '\n')
  const log = (...args) => errput.write('chat-relay: ' + args.join(' ') + '\n')

  bot.once('spawn', () => emit({ type: 'ready', username: bot.username }))

  bot.on('chat', (username, message) => {
    // Never relay our own lines -- the parent would feed them back to the
    // LLM and the loop would chat with itself.
    if (username === bot.username) return
    emit({ type: 'chat', username, message, timestamp: Date.now() / 1000 })
  })

  // Fatal lifecycle: report on stdout (so the parent sees WHY before the
  // pipe closes), then hand control to onFatal (process.exit(1) in main).
  let dead = false
  const fatal = (message) => {
    if (dead) return
    dead = true
    emit({ type: 'error', message })
    onFatal()
  }
  bot.on('kicked', (reason) => fatal(`kicked: ${JSON.stringify(reason)}`))
  bot.on('end', (reason) => fatal(`disconnected: ${reason}`))
  bot.on('error', (err) => fatal(`connection error: ${err.message}`))

  // Outgoing sends go through a rate-limited FIFO: one chat line per
  // sendIntervalMs, tracked across say commands so a burst of short replies
  // is throttled exactly like one long one.
  const queue = []
  let draining = false
  let lastSentAt = 0
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
  async function drain() {
    if (draining) return
    draining = true
    while (queue.length) {
      const wait = lastSentAt + sendIntervalMs - Date.now()
      if (wait > 0) await sleep(wait)
      const line = queue.shift()
      try {
        bot.chat(line)
      } catch (err) {
        log('failed to send chat line:', err.message)
      }
      lastSentAt = Date.now()
    }
    draining = false
  }

  const rl = readline.createInterface({ input })
  rl.on('line', (line) => {
    if (!line.trim()) return
    let msg
    try {
      msg = JSON.parse(line)
    } catch (err) {
      log('failed to parse input line:', err.message)
      return
    }
    if (msg.type !== 'say') {
      log('skipping unknown message type:', JSON.stringify(msg.type))
      return
    }
    if (typeof msg.message !== 'string') {
      log('skipping say with missing/non-string message')
      return
    }
    queue.push(...splitChatMessage(flattenMarkdown(msg.message), maxLen))
    // Fire and forget: drain() catches per-line send failures itself.
    drain()
  })

  return rl
}

// Only connect for real when run as the entry point, not when imported by
// unit tests (same guard as index.mjs).
const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href
if (isMain) {
  const bot = createBot({
    host: process.env.MC_HOST || '127.0.0.1',
    port: Number(process.env.MC_PORT || 25565),
    username: process.env.MC_USERNAME || 'hermes',
  })
  createRelay({
    bot,
    input: process.stdin,
    output: process.stdout,
    onFatal: () => process.exit(1),
  })
}
