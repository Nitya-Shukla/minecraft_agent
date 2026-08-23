import { test } from 'node:test'
import assert from 'node:assert/strict'
import type { Bot } from 'mineflayer'
import { SayQueue, capLines, splitMessage } from '../../src/chat/say.ts'

/**
 * A minimal stand-in for the slice of `Bot` `SayQueue` touches. `chat()` is
 * configurable per-call so a test can make an individual call throw --
 * mirroring mineflayer's real `bot.chat()`, which dereferences
 * `bot._client` and throws a `TypeError` when called before the bot has
 * spawned or after it has disconnected.
 */
class ThrowingBot {
  chatLog: string[] = []
  private callCount = 0

  constructor(private readonly throwOnCall: (callIndex: number) => boolean) {}

  chat(message: string): void {
    const index = this.callCount++
    if (this.throwOnCall(index)) {
      throw new TypeError('bot._client is undefined (not spawned / disconnected)')
    }
    this.chatLog.push(message)
  }
}

/** Polls `predicate` on real timers -- safe even when a test mocks `setTimeout`. */
async function waitFor(predicate: () => boolean, timeoutMs = 2000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error('timed out waiting for condition')
    await new Promise<void>((resolve) => setImmediate(resolve))
  }
}

test('a bot.chat() throw on the first (immediate) send does not crash and does not wedge the queue', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const bot = new ThrowingBot((callIndex) => callIndex === 0)
  const queue = new SayQueue(bot as unknown as Bot, 1000)

  assert.doesNotThrow(() => {
    queue.say('first') // this call's underlying bot.chat() throws
  })
  queue.say('second')

  // The first line's send threw and was dropped; the queue is not wedged --
  // draining continues on the normal pacing schedule for 'second'.
  t.mock.timers.tick(1000)
  await waitFor(() => bot.chatLog.length >= 1)

  assert.deepEqual(bot.chatLog, ['second'], 'the failed line is dropped; the next line still sends')
  queue.stop()
})

test('a bot.chat() throw in the middle of a multi-line queue (deferred/drain path) is survived', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  // Throws only on the second call, which happens from inside the
  // setTimeout-driven drain path, not the synchronous immediate-send path.
  const bot = new ThrowingBot((callIndex) => callIndex === 1)
  const queue = new SayQueue(bot as unknown as Bot, 1000)

  queue.say('one')
  queue.say('two') // will throw when drained
  queue.say('three')

  await waitFor(() => bot.chatLog.length >= 1)
  assert.deepEqual(bot.chatLog, ['one'])

  // Drain 'two' -- bot.chat() throws here; must not propagate/crash.
  assert.doesNotThrow(() => {
    t.mock.timers.tick(1000)
  })

  // Drain 'three' -- queue must still be pacing normally afterwards.
  t.mock.timers.tick(1000)
  await waitFor(() => bot.chatLog.length >= 2)

  assert.deepEqual(bot.chatLog, ['one', 'three'], 'two was dropped by the throw; three still arrives')
  queue.stop()
})

test('capLines leaves a short reply completely untouched', () => {
  const lines = ['one line', 'and another']
  assert.deepEqual(capLines(lines), lines)
})

test('capLines truncates an over-long reply to the cap, replacing the rest with a visible marker', () => {
  const lines = Array.from({ length: 9 }, (_, i) => `line ${i}`)
  const capped = capLines(lines, 6)
  assert.equal(capped.length, 6)
  assert.deepEqual(capped.slice(0, 5), lines.slice(0, 5), 'the kept lines are untouched, not re-summarised')
  assert.equal(capped[5], '... (truncated)')
})

test('a real 9-line dump (observed live: a model echoing a large tool result verbatim) never reaches bot.chat() as all 9 lines', async (t) => {
  // Reproduces the actual incident: a ~2200-character reply split into 9
  // chat-sized lines got the bot "Kicked for spamming" by vanilla's own
  // anti-spam kick, even at the old 1-line/second pacing. capLines is the
  // fix that matters here (bounding how much a single reply can ever send,
  // regardless of pacing) -- this proves it end-to-end through SayQueue,
  // not just the pure capLines() unit above.
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const bot = new ThrowingBot(() => false)
  const queue = new SayQueue(bot as unknown as Bot, 10) // fast pacing; only line COUNT is under test here
  const nineLineMessage = Array.from({ length: 9 }, (_, i) => `x`.repeat(240) + ` line${i}`).join(' ')
  assert.ok(splitMessage(nineLineMessage).length === 9, 'test setup sanity: this message really does split into 9 lines')

  queue.say(nineLineMessage)
  for (let i = 0; i < 10; i++) {
    t.mock.timers.tick(10)
    await waitFor(() => true) // yield a microtask so the drain's setTimeout callback can run
  }

  assert.ok(bot.chatLog.length <= 6, `expected at most 6 lines sent, got ${bot.chatLog.length}`)
  assert.equal(bot.chatLog.at(-1), '... (truncated)')
  queue.stop()
})
