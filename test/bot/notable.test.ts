import { test } from 'node:test'
import assert from 'node:assert/strict'
import minecraftData from 'minecraft-data'
import { notableBlocks, NOTABLE_CACHE_TTL_MS } from '../../src/bot/notable.ts'

const registry = minecraftData('1.21.4')

function fakeBot(overrides: any = {}) {
  return {
    registry,
    blockAt: () => null,
    findBlocks: () => [],
    ...overrides,
  } as any
}

// A fake clock lets these tests control TTL expiry directly instead of
// sleeping real time -- a suite that waits 500ms per assertion is a suite
// people start skipping.
function fakeClock(start = 0) {
  let time = start
  return { now: () => time, advance: (ms: number) => { time += ms } }
}

test('a second call inside the TTL does not re-scan', () => {
  let calls = 0
  const bot = fakeBot({
    findBlocks: () => {
      calls++
      return []
    },
  })
  const clock = fakeClock()

  notableBlocks(bot, clock.now)
  notableBlocks(bot, clock.now)

  assert.equal(calls, 1)
})

test('a call after the TTL expires re-scans', () => {
  let calls = 0
  const bot = fakeBot({
    findBlocks: () => {
      calls++
      return []
    },
  })
  const clock = fakeClock()

  notableBlocks(bot, clock.now)
  clock.advance(NOTABLE_CACHE_TTL_MS + 1)
  notableBlocks(bot, clock.now)

  assert.equal(calls, 2)
})

test('a call exactly at TTL expiry re-scans rather than reusing the stale entry', () => {
  let calls = 0
  const bot = fakeBot({
    findBlocks: () => {
      calls++
      return []
    },
  })
  const clock = fakeClock()

  notableBlocks(bot, clock.now)
  clock.advance(NOTABLE_CACHE_TTL_MS)
  notableBlocks(bot, clock.now)

  assert.equal(calls, 2)
})

test('a failed scan is cached too, so it is not retried inside the window', () => {
  let calls = 0
  const bot = fakeBot({
    findBlocks: () => {
      calls++
      throw new Error('boom')
    },
  })
  const clock = fakeClock()

  assert.deepEqual(notableBlocks(bot, clock.now), {})
  assert.deepEqual(notableBlocks(bot, clock.now), {})

  assert.equal(calls, 1)
})

test('a cached failure is retried once the TTL expires', () => {
  let calls = 0
  const bot = fakeBot({
    findBlocks: () => {
      calls++
      throw new Error('boom')
    },
  })
  const clock = fakeClock()

  notableBlocks(bot, clock.now)
  clock.advance(NOTABLE_CACHE_TTL_MS + 1)
  notableBlocks(bot, clock.now)

  assert.equal(calls, 2)
})
