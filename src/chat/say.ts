import type { Bot } from 'mineflayer'

/**
 * The wire protocol's line limit is 256 characters; we split well under
 * that so newline/JSON framing overhead never pushes a rendered line over
 * the limit.
 */
export const MAX_LINE_LENGTH = 250

/**
 * Paper kicks a client for chatting too fast. One line per second, shared
 * across every `say()` call rather than restarted per call, is what
 * actually protects against that -- two calls issued back-to-back must
 * still land a full second apart.
 */
const SAY_INTERVAL_MS = 1000

/**
 * Flattens the markdown emphasis an LLM is likely to produce in a chat
 * reply into plain text a Minecraft chat box renders as-is. Deliberately
 * not exhaustive -- no nested/combined emphasis, links, or headers -- just
 * enough that a typical reply reads cleanly instead of showing literal
 * asterisks and backticks.
 *
 * Underscores are never touched, on purpose: Minecraft identifiers depend
 * on them (`oak_log`, `diamond_pickaxe`), and treating `_..._` as italic
 * markup would silently corrupt any of them wrapped in underscores.
 */
export function flattenMarkdown(text: string): string {
  return text
    .replace(/\*\*(.+?)\*\*/g, '$1') // **bold**
    .replace(/~~(.+?)~~/g, '$1') // ~~strikethrough~~
    .replace(/`(.+?)`/g, '$1') // `code`
    .replace(/\*(.+?)\*/g, '$1') // *italic* -- after ** is gone, single stars are unambiguous
}

/**
 * Splits `text` into lines no longer than `maxLen`. Prefers breaking on a
 * whitespace boundary so words are not chopped mid-word; a single "word"
 * longer than `maxLen` (nothing to break on) is hard-split as a last
 * resort so the length invariant holds unconditionally.
 */
export function splitMessage(text: string, maxLen = MAX_LINE_LENGTH): string[] {
  if (text.length <= maxLen) return [text]

  const lines: string[] = []
  let current = ''
  for (const word of text.split(' ')) {
    let rest = word
    while (rest.length > maxLen) {
      if (current) {
        lines.push(current)
        current = ''
      }
      lines.push(rest.slice(0, maxLen))
      rest = rest.slice(maxLen)
    }
    const candidate = current ? `${current} ${rest}` : rest
    if (candidate.length > maxLen) {
      lines.push(current)
      current = rest
    } else {
      current = candidate
    }
  }
  if (current) lines.push(current)
  return lines
}

/**
 * Paces `bot.chat()` calls to one per second, shared across every call to
 * `say()` made on this queue -- not a fresh cadence per call. The first
 * line of an otherwise-idle queue sends immediately; everything queued
 * after it waits behind a single timer.
 */
export class SayQueue {
  private readonly pending: string[] = []
  private timer: ReturnType<typeof setTimeout> | undefined

  constructor(
    private readonly bot: Bot,
    private readonly intervalMs = SAY_INTERVAL_MS
  ) {}

  say(message: string): void {
    this.pending.push(...splitMessage(flattenMarkdown(message)))
    this.pump()
  }

  private pump(): void {
    if (this.timer) return // a send is already scheduled; it will drain the next line
    const line = this.pending.shift()
    if (line === undefined) return
    try {
      this.bot.chat(line)
    } catch (err) {
      // mineflayer's real bot.chat() dereferences bot._client, which is
      // undefined before the bot has spawned or after it has disconnected
      // -- a `say` landing in that window throws. That must not crash this
      // process and take every chat-socket client down with it (one
      // client's action must not affect the bot or other clients).
      //
      // The failed line is dropped, not retried: the failure is almost
      // always persistent for the current connection state (not spawned /
      // already disconnected), so an immediate retry would just throw
      // again with no backoff and no chance of succeeding sooner. The
      // queue itself is not wedged, though -- pacing continues below so
      // any remaining lines still get sent once the bot is usable again.
      console.error('SayQueue: bot.chat() threw; dropping this line and continuing', err)
    }
    this.timer = setTimeout(() => {
      this.timer = undefined
      this.pump()
    }, this.intervalMs)
  }

  /** Stops the pending timer so it does not keep firing after shutdown. */
  stop(): void {
    if (this.timer) clearTimeout(this.timer)
    this.timer = undefined
  }
}
