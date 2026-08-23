import { test } from 'node:test'
import assert from 'node:assert/strict'
import minecraftData from 'minecraft-data'
import { mitigate, findPlaceableItem } from '../../src/reflex/mitigations.ts'
import type { WorldState, EntityRef, MoveResult } from '../../src/bot/types.ts'
import type { EatResult, PlaceResult } from '../../src/bot/consume.ts'

const registry = minecraftData('1.21.4')

// Same baseline helper as triggers.test.ts: a fully-healthy, fully-safe
// WorldState that every test overrides only the field(s) it cares about.
function ws(overrides: Partial<WorldState> = {}): WorldState {
  return {
    position: { x: 0, y: 64, z: 0 },
    health: 20,
    food: 20,
    air: 20,
    isOnGround: true,
    velocityY: 0,
    distanceToGroundBelow: 0,
    standingOn: 'stone',
    inventory: [],
    notableBlocks: {},
    nearbyEntities: [],
    nearbyHostiles: [],
    ...overrides,
  }
}

function hostile(distance: number, x = distance): EntityRef {
  return { name: 'zombie', position: { x, y: 64, z: 0 }, distance }
}

/**
 * `mitigate`'s falling branch reads `bot.registry`/`bot.inventory` directly
 * (see mitigations.ts's `findPlaceableItem`), so its fake bot needs those
 * two real pieces of registry data -- per the design spec's "fake the
 * data, not the library" rule, `blocksByName`/`itemsByName` are the real
 * `minecraft-data` registry, not a hand-picked list of block names. Every
 * other library boundary (`moveTo`/`eat`/`place` themselves) is already
 * covered by movement.test.ts/consume.test.ts, so this suite injects
 * simple stand-ins for those via `mitigate`'s `deps` parameter instead of
 * re-proving pathfinder/inventory/network behaviour.
 */
/**
 * `blocks` is a plain `Map` keyed by `"x,y,z"` -- the same hand-built voxel
 * map pattern established across this codebase's tests (mining.ts, place.ts,
 * connect.ts) -- so `surfaceTarget`'s upward scan runs against real
 * `bot.blockAt` semantics (a position with no entry means an unloaded chunk,
 * returning `null`, exactly like a real disconnected/never-generated column)
 * rather than a hand-picked list of "known air positions".
 */
function fakeBot(
  inventory: Array<{ name: string; count: number }> = [],
  blocks: Record<string, string> = {}
) {
  return {
    registry,
    inventory: { items: () => inventory.map((i) => ({ name: i.name, count: i.count, type: registry.itemsByName[i.name]?.id ?? -1 })) },
    blockAt: (pos: { x: number; y: number; z: number }) => {
      const name = blocks[`${pos.x},${pos.y},${pos.z}`]
      return name ? { name } : null
    },
  } as any
}

function moveToStub(result: Partial<MoveResult> = {}): (bot: unknown, p: unknown) => Promise<MoveResult> {
  const calls: unknown[] = []
  const fn = (async (_bot: unknown, p: unknown) => {
    calls.push(p)
    return { arrived: true, position: { x: 0, y: 0, z: 0 }, aborted: false, ...result }
  }) as any
  fn.calls = calls
  return fn
}

test('hostileNearby flees directly away from the nearest hostile', async () => {
  const bot = fakeBot()
  const moveTo = moveToStub()
  const state = ws({ position: { x: 0, y: 64, z: 0 }, nearbyHostiles: [hostile(2), hostile(10)] })
  const outcome = await mitigate(bot, 'hostileNearby', state, null, { moveTo, eat: async () => ({ ate: false }), place: async () => ({ placed: false }) })
  assert.equal(outcome.action, 'flee')
  const target = (moveTo as any).calls[0] as { x: number; z: number }
  // Nearest hostile sits at +x from the bot; fleeing must move it in -x.
  assert.ok(target.x < 0, `expected to flee toward -x, got ${JSON.stringify(target)}`)
})

test('hostileNearby with no hostile in range still flees along a fixed heading, never throws or divides by zero', async () => {
  const bot = fakeBot()
  const moveTo = moveToStub()
  const state = ws({ nearbyHostiles: [] })
  const outcome = await mitigate(bot, 'hostileNearby', state, null, { moveTo, eat: async () => ({ ate: false }), place: async () => ({ placed: false }) })
  assert.equal(outcome.action, 'flee')
  const target = (moveTo as any).calls[0] as { x: number; y: number; z: number }
  assert.ok(Number.isFinite(target.x) && Number.isFinite(target.z))
})

test('drowning surfaces at the real first air block, not a blind offset', async () => {
  // Water fills y+1..y+2, real air starts at y+3 -- well within any fixed
  // offset, so this alone would pass against the old blind "+5" logic too.
  // It exists to pin the exact-position behavior once air genuinely exists.
  const bot = fakeBot([], { '5,42,5': 'water', '5,43,5': 'water', '5,44,5': 'air' })
  const moveTo = moveToStub()
  const state = ws({ position: { x: 5, y: 40, z: 5 }, air: 2 })
  const outcome = await mitigate(bot, 'drowning', state, null, { moveTo, eat: async () => ({ ate: false }), place: async () => ({ placed: false }) })
  assert.equal(outcome.action, 'surface')
  const target = (moveTo as any).calls[0] as { x: number; y: number; z: number }
  assert.deepEqual(target, { x: 5, y: 44, z: 5 })
})

test('drowning in water deeper than the old fixed offset still finds the real surface', async () => {
  // The bug this guards against: the previous mitigation blindly targeted
  // y+5 regardless of actual depth. Water here fills all the way to y+9;
  // a target of y+5 (or anywhere below y+10) is still fully submerged, so
  // the old logic would have "succeeded" at a point that never surfaces,
  // and the reflex would keep re-firing the identical blind target forever
  // -- observed live as the bot sinking in place. Real air only starts at
  // y+10, well past the old fixed offset.
  const from = { x: 5, y: 40, z: 5 }
  const blocks: Record<string, string> = {}
  for (let dy = 1; dy <= 9; dy++) blocks[`${from.x},${from.y + dy},${from.z}`] = 'water'
  blocks[`${from.x},${from.y + 10},${from.z}`] = 'air'
  const bot = fakeBot([], blocks)
  const moveTo = moveToStub()
  const state = ws({ position: from, air: 2 })
  const outcome = await mitigate(bot, 'drowning', state, null, { moveTo, eat: async () => ({ ate: false }), place: async () => ({ placed: false }) })
  assert.equal(outcome.action, 'surface')
  const target = (moveTo as any).calls[0] as { x: number; y: number; z: number }
  assert.deepEqual(target, { x: 5, y: 50, z: 5 }, `expected the real surface at y=50 (y+10), not a blind offset`)
})

test('drowning with no air found within the scan range falls back to the top of the scan rather than throwing', async () => {
  const bot = fakeBot() // no blocks registered at all -> blockAt returns null everywhere
  const moveTo = moveToStub()
  const state = ws({ position: { x: 5, y: 40, z: 5 }, air: 2 })
  const outcome = await mitigate(bot, 'drowning', state, null, { moveTo, eat: async () => ({ ate: false }), place: async () => ({ placed: false }) })
  assert.equal(outcome.action, 'surface')
  const target = (moveTo as any).calls[0] as { x: number; y: number; z: number }
  assert.deepEqual(target, { x: 5, y: 72, z: 5 }, 'falls back to y + MAX_SURFACE_SCAN_BLOCKS (32)')
})

test('hunger calls eat() directly', async () => {
  const bot = fakeBot()
  const eatResult: EatResult = { ate: true, item: 'bread' }
  const outcome = await mitigate(bot, 'hunger', ws({ food: 2 }), null, {
    moveTo: moveToStub(),
    eat: async () => eatResult,
    place: async () => ({ placed: false }),
  })
  assert.deepEqual(outcome, { action: 'eat', result: eatResult })
})

test('hunger with no food on hand still returns the honest eat() result rather than throwing', async () => {
  const bot = fakeBot()
  const noFood: EatResult = { ate: false, reason: 'no_food' }
  const outcome = await mitigate(bot, 'hunger', ws({ food: 2 }), null, {
    moveTo: moveToStub(),
    eat: async () => noFood,
    place: async () => ({ placed: false }),
  })
  assert.deepEqual(outcome, { action: 'eat', result: noFood })
})

test('falling places a block-type item from inventory below the bot', async () => {
  const bot = fakeBot([{ name: 'dirt', count: 5 }])
  const placeCalls: unknown[] = []
  const place = async (_bot: unknown, p: unknown) => {
    placeCalls.push(p)
    return { placed: true } as PlaceResult
  }
  const state = ws({ position: { x: 1, y: 70, z: 2 }, isOnGround: false, velocityY: -0.3, distanceToGroundBelow: null })
  const outcome = await mitigate(bot, 'falling', state, null, { moveTo: moveToStub(), eat: async () => ({ ate: false }), place })
  assert.equal(outcome.action, 'place-below')
  assert.deepEqual(outcome.result, { placed: true })
  const target = placeCalls[0] as { x: number; y: number; z: number; item: string }
  assert.equal(target.item, 'dirt')
  assert.equal(target.y, 69)
})

test('falling with no block-type item held reports the gap without calling place() or throwing', async () => {
  const bot = fakeBot([{ name: 'bread', count: 3 }, { name: 'diamond_sword', count: 1 }])
  let placeCalled = false
  const place = async () => {
    placeCalled = true
    return { placed: true } as PlaceResult
  }
  const outcome = await mitigate(bot, 'falling', ws({ isOnGround: false, velocityY: -0.3 }), null, {
    moveTo: moveToStub(),
    eat: async () => ({ ate: false }),
    place,
  })
  assert.equal(outcome.action, 'place-below')
  assert.deepEqual(outcome.result, { placed: false, reason: 'no_placeable_block' })
  assert.equal(placeCalled, false)
})

test('findPlaceableItem picks the first inventory item that is also a real placeable block', () => {
  const bot = fakeBot([{ name: 'bread', count: 1 }, { name: 'cobblestone', count: 10 }])
  assert.equal(findPlaceableItem(bot), 'cobblestone')
})

test('findPlaceableItem returns null when nothing in inventory is a block', () => {
  const bot = fakeBot([{ name: 'bread', count: 1 }, { name: 'stick', count: 4 }])
  assert.equal(findPlaceableItem(bot), null)
})

test('lowHpCombat with a sudden drop flees immediately without eating', async () => {
  const bot = fakeBot()
  let eatCalled = false
  const moveTo = moveToStub()
  const state = ws({ health: 15, nearbyHostiles: [hostile(3)] })
  // previousHealth 20 -> health 15 is a drop of 5, over HP_DROP_THRESHOLD (4).
  const outcome = await mitigate(bot, 'lowHpCombat', state, 20, {
    moveTo,
    eat: async () => { eatCalled = true; return { ate: true } },
    place: async () => ({ placed: false }),
  })
  assert.equal(outcome.action, 'flee')
  assert.equal(eatCalled, false, 'a sudden drop must not stop to eat')
  assert.equal((moveTo as any).calls.length, 1)
})

test('lowHpCombat with sustained low HP and no sudden drop eats then flees', async () => {
  const bot = fakeBot()
  const calls: string[] = []
  const moveTo = moveToStub()
  const eatResult: EatResult = { ate: true, item: 'bread' }
  const state = ws({ health: 5, nearbyHostiles: [hostile(3)] })
  // previousHealth 6 -> health 5 is only a drop of 1: not sudden. Absolute
  // health (5) is still below the trigger's own LOW_HP_THRESHOLD, which is
  // exactly the "sustained low HP" case this branch exists for.
  const outcome = await mitigate(bot, 'lowHpCombat', state, 6, {
    moveTo: (async (b: unknown, p: unknown) => { calls.push('flee'); return moveTo(b, p) }) as any,
    eat: async () => { calls.push('eat'); return eatResult },
    place: async () => ({ placed: false }),
  })
  assert.equal(outcome.action, 'eatThenFlee')
  assert.deepEqual(outcome.result, { eat: eatResult, flee: { arrived: true, position: { x: 0, y: 0, z: 0 }, aborted: false } })
  assert.deepEqual(calls, ['eat', 'flee'], 'must eat before fleeing')
})

test('lowHpCombat treats a null previousHealth (first observation) as no drop, so it eats then flees', async () => {
  const bot = fakeBot()
  let eatCalled = false
  const outcome = await mitigate(bot, 'lowHpCombat', ws({ health: 3 }), null, {
    moveTo: moveToStub(),
    eat: async () => { eatCalled = true; return { ate: true } },
    place: async () => ({ placed: false }),
  })
  assert.equal(outcome.action, 'eatThenFlee')
  assert.equal(eatCalled, true)
})

test('a mitigation whose underlying call throws returns an honest error result instead of throwing', async () => {
  const bot = fakeBot()
  const outcome = await mitigate(bot, 'hostileNearby', ws({ nearbyHostiles: [hostile(2)] }), null, {
    moveTo: async () => { throw new Error('pathfinder exploded') },
    eat: async () => ({ ate: false }),
    place: async () => ({ placed: false }),
  })
  assert.equal(outcome.action, 'mitigation_error')
  assert.deepEqual(outcome.result, { trigger: 'hostileNearby', error: 'pathfinder exploded' })
})
