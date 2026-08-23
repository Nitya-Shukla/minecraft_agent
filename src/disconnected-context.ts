import type { Bot } from 'mineflayer'
import type { ReflexRunner } from './reflex/runner.ts'

/**
 * The exact message Ruling B (task-15-brief.md) requires every tool call to
 * surface while there is no live bot -- before the first successful
 * connection, and again during any later reconnect gap.
 */
export const DISCONNECTED_MESSAGE = 'bot not connected, reconnecting'

/**
 * Ruling B.1: the disconnected placeholder for `ctx.bot`. A `Proxy` whose
 * `get` trap throws on *any* property or method access -- `move_to`'s
 * handler does `ctx.bot.pathfinder.goto(...)`, and the very first read
 * (`.pathfinder`) throws before `.goto` is ever reached, well before any
 * network- or state-shaped assumption about the bot is touched. Because
 * `server.ts` (Task 13) already converts any thrown/rejected handler error
 * into `{isError: true, content:[{type:'text', text: err.message}]}`, this
 * is the whole mechanism -- no changes to Task 12/13 needed, and the exact
 * required text comes through untouched.
 */
export function disconnectedBot(): Bot {
  return new Proxy(
    {},
    {
      get(): never {
        throw new Error(DISCONNECTED_MESSAGE)
      },
    }
  ) as Bot
}

/**
 * `ctx.reflex`'s counterpart to `disconnectedBot()`. Nothing in the brief
 * requires a specific message here -- `get_status` is the only tool that
 * touches `ctx.reflex`, and it already wraps every field (including
 * `recentEvents()`) in its own `safe()` try/catch, degrading to
 * `'unknown'` regardless of *why* the read failed. Throwing keeps that
 * tool's pre-connection behaviour honest (no reflex has run yet) without
 * inventing a fake empty history.
 */
export function disconnectedReflex(): ReflexRunner {
  return {
    recentEvents(): never {
      throw new Error(DISCONNECTED_MESSAGE)
    },
    isRunning: () => false,
  } as unknown as ReflexRunner
}
