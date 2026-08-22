import { test } from 'node:test'
import assert from 'node:assert/strict'
import type { Bot } from 'mineflayer'
import { SayQueue } from '../../src/chat/say.ts'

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
