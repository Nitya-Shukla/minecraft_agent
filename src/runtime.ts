import type { Bot } from 'mineflayer'
import type { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { createConnectedBot } from './bot/connect.ts'
import { ReflexRunner } from './reflex/runner.ts'
import { startChatServer, type ChatServerHandle } from './chat/server.ts'
import { buildServer } from './mcp/server.ts'
import type { ToolContext } from './mcp/tools/index.ts'
import { disconnectedBot, disconnectedReflex } from './disconnected-context.ts'

export { DISCONNECTED_MESSAGE } from './disconnected-context.ts'

/**
 * Ruling D: no numbers are pinned by the brief for the bot's own reconnect
 * (Task 16's chat-socket-client backoff of "1s -> 30s, jittered" is a
 * different, later component wired on the Python side). 1s start, doubling,
 * capped at 30s: fast enough that a momentary blip (server mid-restart)
 * recovers in a couple of seconds, capped low enough that a genuinely dead
 * server doesn't leave the process retrying minutes apart -- get_status/any
 * tool call surfaces the not-connected error the whole time regardless, so
 * there is no user-visible cost to trying again sooner rather than later.
 */
export interface BackoffOptions {
  initialMs: number
  maxMs: number
  factor: number
}

export const DEFAULT_BACKOFF: BackoffOptions = { initialMs: 1000, maxMs: 30000, factor: 2 }

export interface BuildRuntimeOptions {
  connect?: () => Bot
  startChat?: (bot: Bot, socketPath: string) => Promise<ChatServerHandle>
  socketPath?: string
  backoff?: Partial<BackoffOptions>
}

export interface Runtime {
  readonly server: Server
  readonly bot: Bot
  readonly reflex: ReflexRunner
  readonly chat: ChatServerHandle | null
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/** Resolves on `spawn`, rejects on `end`/`error` -- settles exactly once. */
function waitForConnectOutcome(bot: Bot): Promise<void> {
  return new Promise((resolve, reject) => {
    const onSpawn = (): void => {
      cleanup()
      resolve()
    }
    const onDown = (err?: unknown): void => {
      cleanup()
      reject(err instanceof Error ? err : new Error('bot disconnected before spawning'))
    }
    function cleanup(): void {
      bot.removeListener('spawn', onSpawn)
      bot.removeListener('end', onDown)
      bot.removeListener('error', onDown)
    }
    bot.once('spawn', onSpawn)
    bot.once('end', onDown)
    bot.once('error', onDown)
  })
}

/** Resolves (never rejects) the first time a connected bot goes down. */
function waitForDisconnect(bot: Bot): Promise<void> {
  return new Promise((resolve) => {
    const onDown = (): void => {
      bot.removeListener('end', onDown)
      bot.removeListener('error', onDown)
      resolve()
    }
    bot.once('end', onDown)
    bot.once('error', onDown)
  })
}

/**
 * Retries `connect()` with exponential backoff until one attempt spawns.
 * Each attempt is a brand-new `Bot` (mineflayer has no reconnect-in-place),
 * so a failed attempt's listeners are simply dropped along with it.
 */
async function connectWithBackoff(connect: () => Bot, backoff: BackoffOptions): Promise<Bot> {
  let delay = backoff.initialMs
  for (;;) {
    const bot = connect()
    try {
      await waitForConnectOutcome(bot)
      return bot
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err)
      console.error(`mc-bot: connection attempt failed (${message}); retrying in ${delay}ms`)
      await sleep(delay)
      delay = Math.min(delay * backoff.factor, backoff.maxMs)
    }
  }
}

/**
 * Builds the whole runtime: a long-lived, mutable `ToolContext` handed to
 * `buildServer` exactly once (Ruling B), plus a background lifecycle loop
 * that connects, wires up reflex + chat on success, and reconnects on
 * disconnection -- repeating 1(connect)->2(reflex)->3(chat) for each new
 * connection while the MCP server built here never restarts (Ruling A).
 *
 * Deliberately does not await the first connection: it kicks off `connect`
 * synchronously (so a caller-supplied fake's call count is accurate the
 * instant this returns) and resolves immediately after, so the MCP surface
 * in the returned `server` is servable right away regardless of whether --
 * or how many times -- the bot connection is still retrying.
 */
export async function buildRuntime(opts: BuildRuntimeOptions = {}): Promise<Runtime> {
  const connect = opts.connect ?? createConnectedBot
  const startChat = opts.startChat ?? startChatServer
  const socketPath = opts.socketPath ?? process.env.MC_CHAT_SOCKET ?? '/tmp/mc-bot-chat.sock'
  const backoff: BackoffOptions = { ...DEFAULT_BACKOFF, ...opts.backoff }

  const ctx: ToolContext = { bot: disconnectedBot(), reflex: disconnectedReflex() }
  const server = buildServer(ctx)
  let chatHandle: ChatServerHandle | null = null

  async function lifecycle(): Promise<void> {
    for (;;) {
      const bot = await connectWithBackoff(connect, backoff)
      ctx.bot = bot

      try {
        const reflex = new ReflexRunner(bot)
        reflex.start()
        ctx.reflex = reflex

        // Ruling C: a `ChatServerHandle` cannot be redirected to a new
        // bot, so every (re)connection closes the previous one (if any)
        // and starts a fresh one bound to the newly connected bot.
        if (chatHandle) {
          await chatHandle.close()
          chatHandle = null
        }
        chatHandle = await startChat(bot, socketPath)
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err)
        console.error(`mc-bot: failed to wire up reflex/chat for a new connection: ${message}`)
        // ctx.reflex may already be a real ReflexRunner bound to this dead
        // bot (if reflex.start() succeeded but chat wiring below it threw)
        // -- reset both together so get_status degrades consistently. See
        // the reset below for the full reasoning.
        ctx.bot = disconnectedBot()
        ctx.reflex = disconnectedReflex()
        await sleep(backoff.initialMs)
        continue
      }

      await waitForDisconnect(bot)
      // Ruling B.1: back to the throwing placeholder for the whole gap
      // until the next reconnect succeeds and reassigns ctx.bot again.
      //
      // ctx.reflex resets alongside ctx.bot rather than being left pointing
      // at the now-dead bot's ReflexRunner: get_status is the only consumer
      // of ctx.reflex, and its `safe()` wrapper already degrades every
      // field -- health/food/position via ctx.bot, recentEvents via
      // ctx.reflex -- to 'unknown' independently. Leaving the old
      // ReflexRunner in place would make recentEvents keep returning
      // stale-but-plausible historical events (it has no notion of bot
      // liveness) while the other fields correctly go 'unknown' in the
      // same response -- an inconsistent, misleading answer. There is no
      // other consumer that would benefit from retaining history across a
      // reconnect gap, so a straightforward reset (not a "stale but
      // present" hybrid) keeps the contract simple and honest.
      ctx.bot = disconnectedBot()
      ctx.reflex = disconnectedReflex()
    }
  }

  // Fire-and-forget: the loop above never resolves on its own (design
  // spec §5 -- a disconnection reconnects, it never ends the process),
  // so this only guards against something genuinely unexpected escaping
  // the try/catch above.
  void lifecycle().catch((err) => {
    console.error(`mc-bot: runtime lifecycle crashed unexpectedly: ${err instanceof Error ? (err.stack ?? err.message) : String(err)}`)
  })

  return {
    server,
    get bot() {
      return ctx.bot
    },
    get reflex() {
      return ctx.reflex
    },
    get chat() {
      return chatHandle
    },
  }
}
