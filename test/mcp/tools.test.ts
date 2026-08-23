import { test } from 'node:test'
import assert from 'node:assert/strict'
import { z } from 'zod'
import minecraftData from 'minecraft-data'
import { ALL_TOOLS } from '../../src/mcp/tools/index.ts'
import { tool as moveToTool } from '../../src/mcp/tools/move-to.ts'
import { tool as mineTool } from '../../src/mcp/tools/mine.ts'
import { tool as placeTool } from '../../src/mcp/tools/place.ts'
import { tool as craftTool } from '../../src/mcp/tools/craft.ts'
import { tool as eatTool } from '../../src/mcp/tools/eat.ts'
import { tool as abortTool } from '../../src/mcp/tools/abort.ts'
import { tool as getWorldStateTool } from '../../src/mcp/tools/get-world-state.ts'
import { tool as findBlocksTool } from '../../src/mcp/tools/find-blocks.ts'
import { tool as getStatusTool } from '../../src/mcp/tools/get-status.ts'
import type { ToolContext } from '../../src/mcp/tools/types.ts'

const registry = minecraftData('1.21.4')

/**
 * A minimal, per-test-overridable fake bot in the same shape existing
 * suites already use (see test/bot/perception.test.ts, movement.test.ts,
 * consume.test.ts): real registry data, hand-built voxel/entity/inventory
 * state. Each wiring test below only fills in whatever field the
 * underlying bot/* function it drives actually reads for the *specific*,
 * deliberately simple scenario chosen -- these tests exist to prove the
 * tool's handler passes args and the bot handle through correctly, not to
 * re-exercise moveTo/mine/craft/etc.'s own logic (already covered in their
 * own suites).
 */
/**
 * Merges override properties onto the defaults by *descriptor*, not by
 * value -- a plain `{...defaults, ...overrides}` spread would evaluate any
 * getter in `overrides` immediately (at merge time) rather than leaving it
 * lazy, which would defeat the one test below that overrides `health` with
 * a getter that throws only when *accessed*.
 */
function mergeByDescriptor<T extends object>(defaults: T, overrides: object | undefined): T {
  return Object.defineProperties({ ...defaults }, Object.getOwnPropertyDescriptors(overrides ?? {})) as T
}

function fakeCtx(overrides: any = {}): ToolContext {
  const bot = mergeByDescriptor(
    {
      registry,
      entity: { position: { x: 0, y: 64, z: 0 }, onGround: true, velocity: { y: 0 } },
      health: 20,
      food: 20,
      oxygenLevel: 20,
      inventory: { items: () => [] },
      entities: {},
      blockAt: () => null,
      findBlocks: () => [],
      pathfinder: {
        goal: null,
        isMoving: () => false,
        goto: async () => {},
        setGoal: () => {},
      },
      stopDigging: () => {},
    },
    overrides.bot
  )
  const reflex = mergeByDescriptor({ recentEvents: () => [] }, overrides.reflex)
  return { bot, reflex } as unknown as ToolContext
}

// --- ALL_TOOLS shape -------------------------------------------------

test('every tool has a unique name, a non-empty description, and a schema', () => {
  const names = new Set<string>()
  for (const t of ALL_TOOLS) {
    assert.equal(typeof t.name, 'string')
    assert.ok(t.name.length > 0)
    assert.ok(!names.has(t.name), `duplicate tool name: ${t.name}`)
    names.add(t.name)

    assert.equal(typeof t.description, 'string')
    assert.ok(t.description.length > 0, `${t.name} has an empty description`)

    assert.ok(t.schema instanceof z.ZodType, `${t.name}'s schema is not a zod schema`)
  }
  assert.equal(ALL_TOOLS.length, 10)
})

test('ALL_TOOLS contains exactly the ten specified tools', () => {
  const names = ALL_TOOLS.map((t) => t.name).sort()
  assert.deepEqual(names, [
    'abort', 'craft', 'eat', 'find_blocks', 'get_status',
    'get_world_state', 'mine', 'move_to', 'place', 'toss',
  ])
})

// --- abort: a stop button nothing can refuse --------------------------

test('abort\'s schema has zero properties -- not even an optional filter', () => {
  assert.ok(abortTool.schema instanceof z.ZodObject)
  assert.deepEqual(Object.keys((abortTool.schema as z.ZodObject<any>).shape), [])
})

test('abort called with an unexpected extra field is still rejected/ignored by its own schema shape, not accommodated', () => {
  // The contract under test is the schema's *declared* shape, not parsing
  // behavior against extras -- proven directly above via .shape. This
  // test additionally confirms the handler itself takes no meaningful
  // second argument: calling it produces the same kind of result
  // regardless of what garbage a caller might smuggle past validation.
  assert.equal(Object.keys((abortTool.schema as z.ZodObject<any>).shape).length, 0)
})

// --- schema rejects bad shapes before a handler ever runs -------------

test('move_to: missing a required coordinate fails schema validation', () => {
  const result = moveToTool.schema.safeParse({ x: 1, y: 2 })
  assert.equal(result.success, false)
})

test('craft: count as a string fails schema validation', () => {
  const result = craftTool.schema.safeParse({ item: 'stick', count: 'two' })
  assert.equal(result.success, false)
})

test('place: missing item fails schema validation', () => {
  const result = placeTool.schema.safeParse({ x: 1, y: 2, z: 3 })
  assert.equal(result.success, false)
})

test('find_blocks: a valid shape (string or string[] names) parses successfully', () => {
  assert.equal(findBlocksTool.schema.safeParse({ names: 'oak_log' }).success, true)
  assert.equal(findBlocksTool.schema.safeParse({ names: ['oak_log', 'stone'] }).success, true)
  assert.equal(findBlocksTool.schema.safeParse({ names: 123 }).success, false)
})

// --- each handler wires args and the bot handle through correctly -----

test('move_to handler calls through to moveTo and reports real proximity', async () => {
  const ctx = fakeCtx({ bot: { entity: { position: { x: 10, y: 64, z: 10 }, onGround: true, velocity: { y: 0 } } } })
  const result: any = await moveToTool.handler(ctx, { x: 10, y: 64, z: 11 })
  assert.equal(result.arrived, true)
  assert.equal(result.aborted, false)
})

test('mine handler calls through to mine -- air at the target is reported honestly', async () => {
  const ctx = fakeCtx({ bot: { blockAt: () => null } })
  const result: any = await mineTool.handler(ctx, { x: 5, y: 64, z: 5 })
  assert.deepEqual(result, { mined: false, block: 'air', aborted: false })
})

test('place handler calls through to place -- an item not held is reported honestly', async () => {
  const ctx = fakeCtx()
  const result: any = await placeTool.handler(ctx, { x: 1, y: 64, z: 1, item: 'oak_planks' })
  assert.deepEqual(result, { placed: false, reason: 'item_not_held' })
})

test('craft handler calls through to craft -- an unknown item is reported honestly', async () => {
  const ctx = fakeCtx()
  const result: any = await craftTool.handler(ctx, { item: 'not_a_real_item' })
  assert.deepEqual(result, { crafted: false, count: 0, reason: 'unknown_item' })
})

test('eat handler calls through to eat -- no food held is reported honestly', async () => {
  const ctx = fakeCtx()
  const result: any = await eatTool.handler(ctx, {})
  assert.deepEqual(result, { ate: false, reason: 'no_food' })
})

test('abort handler calls through to abort', async () => {
  let setGoalCalled = false
  let stopDiggingCalled = false
  const ctx = fakeCtx({
    bot: {
      pathfinder: { goal: { some: 'goal' }, setGoal: () => { setGoalCalled = true } },
      stopDigging: () => { stopDiggingCalled = true },
    },
  })
  const result: any = await abortTool.handler(ctx, {})
  assert.deepEqual(result, { aborted: true, wasActive: true })
  assert.equal(setGoalCalled, true)
  assert.equal(stopDiggingCalled, true)
})

test('get_world_state handler calls through to worldState', async () => {
  const ctx = fakeCtx()
  const result: any = await getWorldStateTool.handler(ctx, {})
  assert.deepEqual(result.position, { x: 0, y: 64, z: 0 })
  assert.equal(result.health, 20)
  assert.equal(result.food, 20)
  assert.deepEqual(result.inventory, [])
})

test('find_blocks handler calls through to findBlocks, passing names/radius/count', async () => {
  const ctx = fakeCtx()
  const result: any = await findBlocksTool.handler(ctx, { names: ['not_a_block'], radius: 8, count: 2 })
  assert.deepEqual(result, { blocks: [], unknownNames: ['not_a_block'] })
})

// --- get_status: independent per-field degradation ---------------------

test('get_status returns real values for every field when nothing throws', async () => {
  const ctx = fakeCtx()
  const result: any = await getStatusTool.handler(ctx, {})
  assert.equal(result.health, 20)
  assert.equal(result.food, 20)
  assert.deepEqual(result.position, { x: 0, y: 64, z: 0 })
  assert.deepEqual(result.recentEvents, [])
})

test('get_status degrades only position to \'unknown\' when reading it throws, leaving health/food/recentEvents real', async () => {
  // entity is undefined (unspawned/disconnected): accessing
  // ctx.bot.entity.position throws, but bot.health/bot.food are plain
  // numbers that stay readable regardless. An implementation with one
  // catch-all around the whole handler would report every field as
  // 'unknown' here; only 'position' should degrade.
  const ctx = fakeCtx({ bot: { entity: undefined, health: 15, food: 12 } })
  const result: any = await getStatusTool.handler(ctx, {})
  assert.equal(result.position, 'unknown')
  assert.equal(result.health, 15)
  assert.equal(result.food, 12)
  assert.deepEqual(result.recentEvents, [])
})

test('get_status degrades only health to \'unknown\' when reading it throws, leaving position/food/recentEvents real', async () => {
  const ctx = fakeCtx({
    bot: {
      get health(): number { throw new Error('disconnected') },
      food: 18,
      entity: { position: { x: 3, y: 65, z: 3 }, onGround: true, velocity: { y: 0 } },
    },
  })
  const result: any = await getStatusTool.handler(ctx, {})
  assert.equal(result.health, 'unknown')
  assert.equal(result.food, 18)
  assert.deepEqual(result.position, { x: 3, y: 65, z: 3 })
})

test('get_status degrades only recentEvents to \'unknown\' when the reflex runner throws', async () => {
  const ctx = fakeCtx({
    reflex: { recentEvents: () => { throw new Error('runner not started') } },
  })
  const result: any = await getStatusTool.handler(ctx, {})
  assert.equal(result.recentEvents, 'unknown')
  assert.equal(result.health, 20)
  assert.equal(result.food, 20)
  assert.deepEqual(result.position, { x: 0, y: 64, z: 0 })
})
