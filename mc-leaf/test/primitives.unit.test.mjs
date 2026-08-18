// mc-leaf/test/primitives.unit.test.mjs
//
// Unit tests for the pure parts of primitives.mjs, driven by a stub bot. These
// need NO Minecraft server (unlike primitives.integration.test.mjs) and exist
// because the condition under test -- an entity transiently missing its
// `position` -- cannot be reliably produced on demand against a live world.
import { test } from 'node:test'
import assert from 'node:assert'
import { Vec3 } from 'vec3'
import { get_world_state } from '../primitives.mjs'

function stubBot(entities) {
  const self = { position: new Vec3(0, 64, 0) }
  const bot = {
    entity: self,
    health: 20,
    food: 20,
    inventory: { items: () => [] },
    entities: { 0: self, ...entities },
  }
  return bot
}

test('get_world_state returns the documented shape for a healthy bot', () => {
  const cow = { type: 'mob', name: 'cow', position: new Vec3(3, 64, 0) }
  const state = get_world_state(stubBot({ 1: cow }))

  assert.deepStrictEqual(state.position, { x: 0, y: 64, z: 0 })
  assert.strictEqual(state.health, 20)
  assert.strictEqual(state.food, 20)
  assert.deepStrictEqual(state.inventory, [])
  assert.deepStrictEqual(state.nearby_entities, [
    { type: 'mob', name: 'cow', distance: 3 },
  ])
})

test('one entity missing `position` does not crash get_world_state', () => {
  // Entities can exist in bot.entities without a position (spawn packet
  // processed before the follow-up position packet; entities observed
  // mid-removal). Before the filter guard, e.position.distanceTo() threw here
  // and took down the entire call -- the only perception source Director and
  // Reflex have.
  const broken = { type: 'mob', name: 'zombie' } // no `position` at all
  const cow = { type: 'mob', name: 'cow', position: new Vec3(3, 64, 0) }

  const state = get_world_state(stubBot({ 1: broken, 2: cow }))

  // The call succeeds and the healthy entity is still reported; only the
  // unusable one is skipped.
  assert.deepStrictEqual(state.nearby_entities, [
    { type: 'mob', name: 'cow', distance: 3 },
  ])
})

test('an entity with a null position is skipped rather than throwing', () => {
  const broken = { type: 'object', name: 'item', position: null }
  const state = get_world_state(stubBot({ 1: broken }))
  assert.deepStrictEqual(state.nearby_entities, [])
})

test('entities beyond 16 blocks are still excluded', () => {
  const farCow = { type: 'mob', name: 'cow', position: new Vec3(100, 64, 0) }
  const state = get_world_state(stubBot({ 1: farCow }))
  assert.deepStrictEqual(state.nearby_entities, [])
})
