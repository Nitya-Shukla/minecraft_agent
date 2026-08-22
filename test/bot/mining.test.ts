import { test } from 'node:test'
import assert from 'node:assert/strict'
import pathfinderPkg from 'mineflayer-pathfinder'
import { mine } from '../../src/bot/mining.ts'
import type { ItemStack } from '../../src/bot/types.ts'

const { goals } = pathfinderPkg

function pathfinderError(name: string, message: string): Error {
  const err = new Error(message)
  err.name = name
  return err
}

interface FakeBlock {
  name: string
  position: { x: number; y: number; z: number }
}

function fakeBot(overrides: {
  position?: { x: number; y: number; z: number }
  blockAt?: () => FakeBlock | null
  goto?: (goal: unknown) => Promise<void>
  dig?: (block: FakeBlock) => Promise<void>
  entities?: Record<string, unknown>
  items?: () => ItemStack[]
} = {}) {
  const position = overrides.position ?? { x: 0, y: 64, z: 0 }
  const digCalls: FakeBlock[] = []
  const gotoCalls: unknown[] = []
  const bot = {
    entity: { position },
    world: {},
    entities: overrides.entities ?? {},
    inventory: { items: overrides.items ?? (() => []) },
    pathfinder: {
      goal: null,
      goto:
        overrides.goto ??
        (async (goal: unknown) => {
          gotoCalls.push(goal)
        }),
    },
    blockAt: overrides.blockAt ?? (() => null),
    dig:
      overrides.dig ??
      (async (block: FakeBlock) => {
        digCalls.push(block)
      }),
  }
  return { bot: bot as any, digCalls, gotoCalls }
}

// --- mining air --------------------------------------------------------

test('mining air returns {mined:false, block:"air"} without approaching or digging', async () => {
  const { bot, digCalls, gotoCalls } = fakeBot({
    blockAt: () => ({ name: 'air', position: { x: 1, y: 64, z: 1 } }),
  })
  const result = await mine(bot, { x: 1, y: 64, z: 1 })
  assert.deepEqual(result, { mined: false, block: 'air', aborted: false })
  assert.equal(digCalls.length, 0)
  assert.equal(gotoCalls.length, 0)
})

test('an unloaded chunk (blockAt returns null) is treated the same as air', async () => {
  const { bot, digCalls } = fakeBot({ blockAt: () => null })
  const result = await mine(bot, { x: 1, y: 64, z: 1 })
  assert.deepEqual(result, { mined: false, block: 'air', aborted: false })
  assert.equal(digCalls.length, 0)
})

// --- out of reach --------------------------------------------------------

test('out of reach after approaching refuses without calling bot.dig', async () => {
  // The approach goto resolves (as a stance that's already "fine" to
  // pathfinder would) but the fake bot never actually moves, so it's left
  // far from the target -- this must refuse, not swing blind.
  const { bot, digCalls } = fakeBot({
    position: { x: 0, y: 64, z: 0 },
    blockAt: () => ({ name: 'stone', position: { x: 100, y: 64, z: 100 } }),
    goto: async () => {},
  })
  const result = await mine(bot, { x: 100, y: 64, z: 100 })
  assert.equal(result.mined, false)
  assert.equal(result.reason, 'out_of_reach')
  assert.equal(digCalls.length, 0)
})

// --- approach preemption --------------------------------------------------

test('GoalChanged during the approach reports aborted:true without digging, and does not throw', async () => {
  const { bot, digCalls } = fakeBot({
    blockAt: () => ({ name: 'stone', position: { x: 1, y: 64, z: 1 } }),
    goto: async () => {
      throw pathfinderError('GoalChanged', 'The goal was changed before it could be completed!')
    },
  })
  const result = await mine(bot, { x: 1, y: 64, z: 1 })
  assert.deepEqual(result, { mined: false, block: 'stone', aborted: true })
  assert.equal(digCalls.length, 0)
})

test('PathStopped during the approach reports aborted:true without digging, and does not throw', async () => {
  const { bot, digCalls } = fakeBot({
    blockAt: () => ({ name: 'stone', position: { x: 1, y: 64, z: 1 } }),
    goto: async () => {
      throw pathfinderError('PathStopped', 'Path was stopped before it could be completed!')
    },
  })
  const result = await mine(bot, { x: 1, y: 64, z: 1 })
  assert.deepEqual(result, { mined: false, block: 'stone', aborted: true })
  assert.equal(digCalls.length, 0)
})

// --- digging aborted vs genuine dig error ---------------------------------

test('Error("Digging aborted") becomes {mined:false, aborted:true} and does not throw', async () => {
  const { bot } = fakeBot({
    position: { x: 10, y: 64, z: 10 },
    blockAt: () => ({ name: 'stone', position: { x: 10, y: 64, z: 11 } }),
    goto: async () => {},
    dig: async () => {
      throw new Error('Digging aborted')
    },
  })
  const result = await mine(bot, { x: 10, y: 64, z: 11 })
  assert.deepEqual(result, { mined: false, block: 'stone', aborted: true })
})

test('a genuine dig error (not "Digging aborted") propagates rather than being swallowed', async () => {
  const { bot } = fakeBot({
    position: { x: 0, y: 64, z: 1 },
    blockAt: () => ({ name: 'stone', position: { x: 0, y: 64, z: 1 } }),
    goto: async () => {},
    dig: async () => {
      throw new Error('some other dig failure')
    },
  })
  await assert.rejects(() => mine(bot, { x: 0, y: 64, z: 1 }), /some other dig failure/)
})

// --- verifying the break actually took ------------------------------------

test('bot.dig() resolving without the block actually changing is not reported as mined', async () => {
  const { bot } = fakeBot({
    position: { x: 0, y: 64, z: 1 },
    // The block never changes: dig() resolves, but the server never
    // actually removed it.
    blockAt: () => ({ name: 'stone', position: { x: 0, y: 64, z: 1 } }),
    goto: async () => {},
    dig: async () => {},
  })
  const result = await mine(bot, { x: 0, y: 64, z: 1 })
  assert.equal(result.mined, false)
  assert.equal(result.reason, 'dig_not_confirmed')
})

// --- pickup: measured delta, not assumption -------------------------------

test('a successful dig reports pickedUp from the measured inventory delta', async () => {
  let blockState = 'stone'
  let inventory: ItemStack[] = []
  let pickupGotoCalled = false
  const dropEntity = { position: { x: 5, y: 64, z: 5 }, name: 'item' }

  const { bot } = fakeBot({
    position: { x: 5, y: 64, z: 4 },
    blockAt: () => ({ name: blockState, position: { x: 5, y: 64, z: 5 } }),
    goto: async (goal: unknown) => {
      if (goal instanceof goals.GoalFollow) {
        pickupGotoCalled = true
        // Simulate the walk actually landing the bot on the drop.
        inventory = [{ name: 'oak_log', count: 1 }]
      }
    },
    dig: async () => {
      blockState = 'air'
    },
    entities: { '1': dropEntity },
    items: () => inventory,
  })

  const result = await mine(bot, { x: 5, y: 64, z: 5 })
  assert.equal(result.mined, true)
  assert.equal(pickupGotoCalled, true)
  assert.deepEqual(result.pickedUp, [{ name: 'oak_log', count: 1 }])
})

test('no drop entity nearby: mined:true, pickedUp is empty rather than invented', async () => {
  let blockState = 'stone'
  const { bot } = fakeBot({
    position: { x: 5, y: 64, z: 4 },
    blockAt: () => ({ name: blockState, position: { x: 5, y: 64, z: 5 } }),
    goto: async () => {},
    dig: async () => {
      blockState = 'air'
    },
    entities: {},
    items: () => [],
  })

  const result = await mine(bot, { x: 5, y: 64, z: 5 })
  assert.equal(result.mined, true)
  assert.deepEqual(result.pickedUp, [])
})

test('pickup timing out still reports mined:true, with no invented pickedUp', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let blockState = 'stone'
  const dropEntity = { position: { x: 5, y: 64, z: 5 }, name: 'item' }

  const { bot } = fakeBot({
    position: { x: 5, y: 64, z: 4 },
    blockAt: () => ({ name: blockState, position: { x: 5, y: 64, z: 5 } }),
    goto: async (goal: unknown) => {
      if (goal instanceof goals.GoalFollow) {
        // The drop is unreachable: this goto never resolves.
        return new Promise(() => {})
      }
    },
    dig: async () => {
      blockState = 'air'
    },
    entities: { '1': dropEntity },
    items: () => [],
  })

  const resultPromise = mine(bot, { x: 5, y: 64, z: 5 })
  // Let the microtask chain up to mine()'s `setTimeout` call (approach,
  // dig, and finding the drop are all resolved promises with no real
  // timer in between) drain before advancing the mocked clock.
  await new Promise((resolve) => setImmediate(resolve))
  t.mock.timers.tick(10_000)
  const result = await resultPromise
  assert.equal(result.mined, true)
  assert.deepEqual(result.pickedUp, [])
})

test('pickup goto rejecting (drop despawned mid-walk) still reports mined:true honestly', async () => {
  let blockState = 'stone'
  const dropEntity = { position: { x: 5, y: 64, z: 5 }, name: 'item' }

  const { bot } = fakeBot({
    position: { x: 5, y: 64, z: 4 },
    blockAt: () => ({ name: blockState, position: { x: 5, y: 64, z: 5 } }),
    goto: async (goal: unknown) => {
      if (goal instanceof goals.GoalFollow) {
        throw new Error('entity no longer exists')
      }
    },
    dig: async () => {
      blockState = 'air'
    },
    entities: { '1': dropEntity },
    items: () => [],
  })

  const result = await mine(bot, { x: 5, y: 64, z: 5 })
  assert.equal(result.mined, true)
  assert.deepEqual(result.pickedUp, [])
})

// --- pickup timer must not leak -------------------------------------------

test('a successful pickup clears its timeout timer instead of leaking a live one', async () => {
  // Promise.race settles on whichever side wins but never cancels the
  // loser. If collectDrop's internal timeout isn't explicitly cleared once
  // the walk (the winning side here) resolves, its setTimeout keeps a live
  // handle pending for the rest of the pickup timeout on every successful
  // pickup -- a leaked timer, not just a slow test suite. Instrumenting
  // the real global setTimeout/clearTimeout (rather than node:test's mock
  // timers, which don't expose "was this handle cleared") is the only way
  // to observe that directly: this fails against a version that races the
  // timeout without ever calling clearTimeout on it, because `cleared`
  // stays empty while `scheduled` does not.
  const realSetTimeout = globalThis.setTimeout
  const realClearTimeout = globalThis.clearTimeout
  const scheduled: ReturnType<typeof setTimeout>[] = []
  const cleared: ReturnType<typeof setTimeout>[] = []

  globalThis.setTimeout = ((handler: Parameters<typeof setTimeout>[0], ms?: number) => {
    const id = realSetTimeout(handler, ms)
    scheduled.push(id)
    return id
  }) as typeof setTimeout

  globalThis.clearTimeout = ((id: Parameters<typeof clearTimeout>[0]) => {
    cleared.push(id as ReturnType<typeof setTimeout>)
    return realClearTimeout(id)
  }) as typeof clearTimeout

  try {
    let blockState = 'stone'
    const dropEntity = { position: { x: 5, y: 64, z: 5 }, name: 'item' }
    const { bot } = fakeBot({
      position: { x: 5, y: 64, z: 4 },
      blockAt: () => ({ name: blockState, position: { x: 5, y: 64, z: 5 } }),
      goto: async () => {
        // The pickup walk resolves immediately: it wins the race against
        // the timeout, which is exactly the case the leak hits.
      },
      dig: async () => {
        blockState = 'air'
      },
      entities: { '1': dropEntity },
      items: () => [],
    })

    await mine(bot, { x: 5, y: 64, z: 5 })
  } finally {
    globalThis.setTimeout = realSetTimeout
    globalThis.clearTimeout = realClearTimeout
  }

  assert.ok(scheduled.length > 0, 'expected the pickup timeout to have been scheduled')
  assert.deepEqual(cleared, scheduled, 'every scheduled pickup timeout must be cleared, not left pending')
})
