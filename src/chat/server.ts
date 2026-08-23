import net from 'node:net'
import fs from 'node:fs/promises'
import type { Bot } from 'mineflayer'
import { SayQueue } from './say.ts'

export interface ChatServerHandle {
  close(): Promise<void>
}

interface SayCommand {
  type: 'say'
  message: string
}

function isSayCommand(value: unknown): value is SayCommand {
  return (
    typeof value === 'object' &&
    value !== null &&
    (value as { type?: unknown }).type === 'say' &&
    typeof (value as { message?: unknown }).message === 'string'
  )
}

/**
 * Writes `line` to `socket`, tolerating one that is already closing or
 * closed. `net.Socket#write()` is asynchronous and non-blocking by
 * construction -- Node queues the data internally and drains it as the
 * network allows (see `@types/node`'s own note on `net.Socket#bufferSize`:
 * "`socket.write()` always works"), so a slow/backpressured client never
 * blocks this call, and this call never blocks delivery to any other
 * client. Verified directly (not assumed): writing to an already-destroyed
 * socket returns `false` rather than throwing. The socket's own
 * `close`/`error` listener, not this function, is what drops it from
 * `clients`.
 */
function safeWrite(socket: net.Socket, line: string): void {
  if (socket.destroyed) return
  try {
    socket.write(line)
  } catch {
    // Belt-and-suspenders: a write racing a socket's own teardown must
    // never take the rest of the server down with it.
  }
}

/**
 * Starts the chat bridge: a Unix domain socket at `socketPath` that pushes
 * the bot's in-game chat to every connected client and accepts a minimal
 * `say` command back. Design spec §4 "Chat" -- one-way push plus one
 * fire-and-forget command, no ids, no correlation, no timeouts.
 */
export async function startChatServer(bot: Bot, socketPath: string): Promise<ChatServerHandle> {
  // A prior unclean shutdown can leave a stale socket file behind, which
  // `listen()` refuses to bind over. No liveness probe or ownership guard
  // beyond that: this process's lifetime *is* the bot's lifetime (design
  // spec §2/§7), so there is nothing left to race -- only a leftover file
  // to clear before binding.
  await fs.rm(socketPath, { force: true })

  const clients = new Set<net.Socket>()
  const sayQueue = new SayQueue(bot)

  function broadcast(payload: unknown): void {
    const line = `${JSON.stringify(payload)}\n`
    // Per-client, independent, non-blocking writes -- see `safeWrite`. A
    // slow subscriber's socket buffers internally; it never delays this
    // loop reaching the next client.
    for (const socket of clients) safeWrite(socket, line)
  }

  function onChat(username: string, message: string): void {
    if (username === bot.username) return // never echo the bot's own chat back to itself
    broadcast({ event: 'chat', username, message, timestamp: Date.now() / 1000 })
  }
  bot.on('chat', onChat)

  const server = net.createServer((socket) => {
    clients.add(socket)
    let buffer = ''

    safeWrite(socket, `${JSON.stringify({ event: 'ready', username: bot.username })}\n`)

    function drop(): void {
      clients.delete(socket)
    }
    // An unhandled 'error' on an EventEmitter with no listener throws and
    // would crash the whole process -- this listener is required, not
    // just cleanup.
    socket.on('error', drop)
    socket.on('close', drop)

    socket.on('data', (chunk: Buffer) => {
      buffer += chunk.toString('utf8')
      let newlineAt = buffer.indexOf('\n')
      while (newlineAt !== -1) {
        const line = buffer.slice(0, newlineAt)
        buffer = buffer.slice(newlineAt + 1)
        newlineAt = buffer.indexOf('\n')
        if (!line.trim()) continue

        let parsed: unknown
        try {
          parsed = JSON.parse(line)
        } catch {
          continue // malformed JSON from one client must not affect the server or others
        }
        if (isSayCommand(parsed)) sayQueue.say(parsed.message)
        // any other/unrecognized `type` is ignored silently -- there is no
        // error channel back to a fire-and-forget client (design spec §4)
      }
    })
  })

  await new Promise<void>((resolve, reject) => {
    server.once('error', reject)
    server.listen(socketPath, () => {
      server.off('error', reject)
      resolve()
    })
  })

  return {
    async close(): Promise<void> {
      bot.off('chat', onChat)
      sayQueue.stop()
      for (const socket of clients) socket.destroy()
      clients.clear()
      await new Promise<void>((resolve, reject) => {
        server.close((err) => (err ? reject(err) : resolve()))
      })
    },
  }
}
