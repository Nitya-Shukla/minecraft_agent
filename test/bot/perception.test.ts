import { test } from 'node:test'
import assert from 'node:assert/strict'
import minecraftData from 'minecraft-data'
import { findBlocks, worldState, NOTABLE_CACHE_TTL_MS } from '../../src/bot/perception.ts'

const registry = minecraftData('1.21.4')

function fakeBot(overrides: any = {}) {
  return {
    registry,
    entity: { position: { x: 0.5, y: 64, z: 0.5 }, onGround: true, velocity: { y: 0 } },
    health: 20,
    food: 20,
    oxygenLevel: 20,
    inventory: { items: () => [] },
    entities: {},
    blockAt: () => null,
    findBlocks: () => [],
    ...overrides,
  } as any
}

test('NOTABLE_CACHE_TTL_MS is 500', () => {
  assert.equal(NOTABLE_CACHE_TTL_MS, 500)
})

// --- findBlocks -------------------------------------------------------

test('unknown block names are reported, not thrown', () => {
  const result = findBlocks(fakeBot(), { names: ['oak_log', 'not_a_block'] })
  assert.deepEqual(result.unknownNames, ['not_a_block'])
})

test('known names produce no unknownNames entries', () => {
  const result = findBlocks(fakeBot(), { names: 'oak_log' })
  assert.deepEqual(result.unknownNames, [])
})

test('results are nearest-first with real distances computed from the feet', () => {
  // Bot feet at (0, 64, 0). Positions given deliberately out of order so a
  // buggy implementation that trusts input order (or a pre-baked "distance"
  // field the fake never supplies) would fail this.
  const far = { x: 10, y: 64, z: 0 } // distance 10
  const near = { x: 3, y: 64, z: 0 } // distance 3
  const mid = { x: 0, y: 64, z: 6 } // distance 6
  const bot = fakeBot({
    entity: { position: { x: 0, y: 64, z: 0 }, onGround: true, velocity: { y: 0 } },
    findBlocks: () => [far, near, mid],
    blockAt: (pos: { x: number; y: number; z: number }) => ({ name: 'oak_log', position: pos }),
  })

  const result = findBlocks(bot, { names: 'oak_log' })

  assert.deepEqual(
    result.blocks.map((b) => b.position),
    [near, mid, far]
  )
  assert.deepEqual(
    result.blocks.map((b) => b.distance),
    [3, 6, 10]
  )
})

test('radius is clamped to at most 64 before reaching bot.findBlocks', () => {
  let seenMaxDistance: number | undefined
  const bot = fakeBot({
    findBlocks: (opts: { maxDistance: number }) => {
      seenMaxDistance = opts.maxDistance
      return []
    },
  })
  findBlocks(bot, { names: 'oak_log', radius: 999 })
  assert.equal(seenMaxDistance, 64)
})

test('radius is clamped to at least 1', () => {
  let seenMaxDistance: number | undefined
  const bot = fakeBot({
    findBlocks: (opts: { maxDistance: number }) => {
      seenMaxDistance = opts.maxDistance
      return []
    },
  })
  findBlocks(bot, { names: 'oak_log', radius: -5 })
  assert.equal(seenMaxDistance, 1)
})

test('count is clamped into [1, 256] and limits the returned blocks', () => {
  const positions = Array.from({ length: 10 }, (_, i) => ({ x: i, y: 64, z: 0 }))
  const bot = fakeBot({
    entity: { position: { x: 0, y: 64, z: 0 }, onGround: true, velocity: { y: 0 } },
    findBlocks: () => positions,
    blockAt: (pos: { x: number; y: number; z: number }) => ({ name: 'oak_log', position: pos }),
  })
  const result = findBlocks(bot, { names: 'oak_log', count: 3 })
  assert.equal(result.blocks.length, 3)
})

// --- worldState: standingOn --------------------------------------------

test('standingOn reports the block registry name when standing on land', () => {
  const bot = fakeBot({
    blockAt: (pos: { y: number }) => (pos.y === 63 ? { name: 'grass_block' } : null),
  })
  assert.equal(worldState(bot).standingOn, 'grass_block')
})

test('standingOn reports leaves so canopy-standing is distinguishable from land', () => {
  const bot = fakeBot({
    blockAt: (pos: { y: number }) => (pos.y === 63 ? { name: 'oak_leaves' } : null),
  })
  assert.equal(worldState(bot).standingOn, 'oak_leaves')
})

test('standingOn is null in midair', () => {
  const bot = fakeBot({
    blockAt: (pos: { y: number }) => (pos.y === 63 ? { name: 'air' } : null),
  })
  assert.equal(worldState(bot).standingOn, null)
})

// --- worldState: notableBlocks ------------------------------------------

test('notableBlocks is {} when the scan throws', () => {
  const bot = fakeBot({
    findBlocks: () => {
      throw new Error('boom')
    },
  })
  assert.deepEqual(worldState(bot).notableBlocks, {})
})

// --- worldState: entity guard ---------------------------------------------

test('a positionless entity does not break the snapshot', () => {
  const bot = fakeBot({ entities: { 1: { name: 'zombie', kind: 'Hostile mobs' } } })
  assert.doesNotThrow(() => worldState(bot))
  const state = worldState(bot)
  assert.deepEqual(state.nearbyEntities, [])
  assert.deepEqual(state.nearbyHostiles, [])
})

test('nearbyHostiles contains only hostile mobs, nearest-first, with full positions', () => {
  const bot = fakeBot({
    entity: { position: { x: 0, y: 64, z: 0 }, onGround: true, velocity: { y: 0 } },
    entities: {
      1: { name: 'zombie', kind: 'Hostile mobs', position: { x: 5, y: 64, z: 0 } },
      2: { name: 'cow', kind: 'Passive mobs', position: { x: 1, y: 64, z: 0 } },
      3: { name: 'skeleton', kind: 'Hostile mobs', position: { x: 2, y: 64, z: 0 } },
    },
  })
  const state = worldState(bot)
  assert.deepEqual(
    state.nearbyHostiles.map((h) => h.name),
    ['skeleton', 'zombie']
  )
  assert.deepEqual(state.nearbyHostiles[0]!.position, { x: 2, y: 64, z: 0 })
  assert.equal(state.nearbyEntities.length, 3)
})
