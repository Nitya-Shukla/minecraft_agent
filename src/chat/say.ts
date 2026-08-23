import type { Bot } from 'mineflayer'

/**
 * The wire protocol's line limit is 256 characters; we split well under
 * that so newline/JSON framing overhead never pushes a rendered line over
 * the limit.
 */
export const MAX_LINE_LENGTH = 250

/**
 * Vanilla's own anti-spam kick (not a Paper config toggle) tracks a spam
 * counter per player: +20 per chat line sent, -1 per server tick (20
 * ticks/sec), kicking once it crosses a threshold. At exactly 1000ms
 * between lines, the +20 from one line and the -20/sec of decay cancel out
 * exactly -- a zero-margin steady state, not a safety margin. Observed
 * live: a 9-line reply (a model dumping a large tool result verbatim into
 * chat -- see `MAX_LINES_PER_SAY` below for the other half of this fix) got
 * "Kicked for spamming" at that pacing, most plausibly from ordinary event
 * loop/timer jitter tipping the balance during a long burst. 1500ms gives
 * real headroom (decay outpaces the increment by 10/sec) rather than
 * relying on perfectly exact timer intervals to net to zero.
 */
export const SAY_INTERVAL_MS = 1500

/**
 * Hard cap on how many lines a single `say()` call will ever enqueue.
 * A legitimate conversational reply essentially never needs this many
 * lines; when a reply does, it is far more likely to be a model dumping
 * structured tool output verbatim (observed live: a 2246-character
 * world-state dump) than a message actually meant to be read in-game.
 * Capped, not merely paced slower, because pacing alone still means
 * eventually sending an unbounded number of lines for an unbounded
 * response -- the actual protection against a runaway reply is a ceiling,
 * with a visible marker so it's clear to a reader that more was cut, not a
 * silently truncated mid-sentence line.
 */
const MAX_LINES_PER_SAY = 6
const TRUNCATION_MARKER = '... (truncated)'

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
 * Truncates `lines` to at most `maxLines`, replacing whatever falls off
 * the end with a single visible marker line rather than silently dropping
 * it -- a reader (or a log) can tell more was cut, instead of a reply that
 * just stops mid-thought with no indication anything is missing. A no-op
 * when `lines` already fits.
 */
export function capLines(lines: string[], maxLines = MAX_LINES_PER_SAY): string[] {
  if (lines.length <= maxLines) return lines
  return [...lines.slice(0, maxLines - 1), TRUNCATION_MARKER]
}

/**
 * Paces `bot.chat()` calls to one per interval, shared across every call to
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
    this.pending.push(...capLines(splitMessage(flattenMarkdown(message))))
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
