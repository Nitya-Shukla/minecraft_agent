import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import minecraftData from 'minecraft-data'
import { Vec3 } from 'vec3'
// @ts-expect-error -- no types shipped for these deep imports; they are the
// real mineflayer plugins (bot.consume, bot.equip, bot._genericPlace,
// bot.placeBlock), injected directly onto a fake bot below so eating and
// placing run genuine plugin logic instead of a hand-written stand-in. See
// the module doc comment.
import inventoryPluginInject from 'mineflayer/lib/plugins/inventory.js'
// @ts-expect-error -- see above
import simpleInventoryPluginInject from 'mineflayer/lib/plugins/simple_inventory.js'
// @ts-expect-error -- see above
import genericPlacePluginInject from 'mineflayer/lib/plugins/generic_place.js'
// @ts-expect-error -- see above
import placeBlockPluginInject from 'mineflayer/lib/plugins/place_block.js'
import prismarineItemLoader from 'prismarine-item'
import type { Item as PrismarineItem } from 'prismarine-item'
import { eat, place } from '../../src/bot/consume.ts'

/**
 * This suite runs mineflayer's *real* `consume`, `equip` and
 * `placeBlock`/`_genericPlace` (the actual plugins from
 * `mineflayer/lib/plugins/{inventory,simple_inventory,generic_place,place_block}.js`)
 * against the real `minecraft-data('1.21.4')` registry -- `bot.registry.foodsByName`
 * for what counts as food, `bot.registry.supportFeature` for protocol
 * branching -- and a real in-memory inventory (created by injecting
 * `inventory.js` itself, so `bot.heldItem`, `bot.quickBarSlot` and
 * `bot.inventory` are the library's own, not reimplemented). A previous
 * implementation of a sibling function in this codebase (`craft`) was
 * tested against a hand-written fake and failed on first contact with a
 * real server -- see task-8-brief.md -- so this suite avoids repeating
 * that mistake for `eat`/`place`.
 *
 * The only things simulated are actual network round trips:
 * - `bot._client.write` is a no-op recorder (packets are never really
 *   sent), except that a `block_place` write optionally mutates the fake
 *   voxel map -- standing in for the server accepting the placement -- so
 *   `bot.placeBlock`'s own before/after `blockAt` check (real, unmodified
 *   `place_block.js` code) sees a genuine change.
 * - `set_cooldown` (what `bot.consume()` actually waits on -- see
 *   `inventory.js`) is emitted on the fake `_client` right after the
 *   `use_item` packet would have been sent.
 * - `bot.lookAt` and `bot.swingArm` are stubbed no-ops: real implementations
 *   live in `physics.js`, a full physics/world simulation unrelated to
 *   what this suite exercises (the same boundary `mining.ts`'s tests draw
 *   around `bot.pathfinder.goto`).
 *
 * `bot.blockAt` is the one hand-built voxel map, per the design spec's
 * "fake the data, not the library" rule (§6): a plain `Map` keyed by
 * position, exactly the pattern `mining.ts`/`crafting.ts`'s tests use.
 */

const registry = minecraftData('1.21.4')
// Same documented boundary cast as crafting.test.ts: the shipped .d.ts
// declares an ESM default for a CommonJS `module.exports = loader`.
const loadItem = prismarineItemLoader as unknown as (registry: unknown) => typeof PrismarineItem
const Item = loadItem(registry)

function itemId(name: string): number {
  const item = registry.itemsByName[name]
  if (!item) throw new Error(`test setup: unknown item ${name}`)
  return item.id
}

function posKey(p: { x: number; y: number; z: number }): string {
  return `${p.x},${p.y},${p.z}`
}

// Reverse of generic_place.js's vectorToDirection -- needed only to decode
// the outgoing `block_place` packet back into which neighbor position the
// server would have actually changed.
const DIRECTION_TO_OFFSET: Record<number, { x: number; y: number; z: number }> = {
  0: { x: 0, y: -1, z: 0 },
  1: { x: 0, y: 1, z: 0 },
  2: { x: 0, y: 0, z: -1 },
  3: { x: 0, y: 0, z: 1 },
  4: { x: -1, y: 0, z: 0 },
  5: { x: 1, y: 0, z: 0 },
}

interface TestBotOptions {
  inventory?: Array<{ name: string; count: number }>
  food?: number
  gameMode?: string
  position?: { x: number; y: number; z: number }
  /** Blocks present in the fake world, keyed by exact integer position. */
  blocks?: Record<string, 'block' | 'empty'>
  /** Whether a `block_place` write actually mutates the world (default true). */
  confirmPlacement?: boolean
}

function createTestBot(options: TestBotOptions = {}) {
  const bot = new EventEmitter() as any
  bot.registry = registry
  bot.version = '1.21.4'
  bot.supportFeature = registry.supportFeature.bind(registry)
  bot.entity = { position: options.position ?? { x: 0, y: 64, z: 0 }, yaw: 0, pitch: 0 }
  bot.game = { gameMode: options.gameMode ?? 'survival' }
  bot.food = options.food ?? 20

  const writes: Array<{ name: string; packet: any }> = []
  bot._client = new EventEmitter()
  bot._client.write = (name: string, packet: any) => {
    writes.push({ name, packet })
    if (name === 'block_place' && options.confirmPlacement !== false) {
      const offset = DIRECTION_TO_OFFSET[packet.direction as number]!
      const dest = { x: packet.location.x + offset.x, y: packet.location.y + offset.y, z: packet.location.z + offset.z }
      blocks.set(posKey(dest), 'block')
    }
  }

  bot.lookAt = async () => {}
  bot.swingArm = () => {}

  const blocks = new Map<string, 'block' | 'empty'>(Object.entries(options.blocks ?? {}))
  bot.blockAt = (pos: { x: number; y: number; z: number }) => {
    const boundingBox = blocks.get(posKey(pos)) ?? 'empty'
    return { name: boundingBox === 'block' ? 'placed_or_present' : 'air', type: boundingBox === 'block' ? 1 : 0, boundingBox, position: new Vec3(pos.x, pos.y, pos.z) }
  }

  inventoryPluginInject(bot, { hideErrors: false })
  simpleInventoryPluginInject(bot)
  genericPlacePluginInject(bot)
  placeBlockPluginInject(bot)

  let slot = bot.inventory.inventoryStart
  for (const stack of options.inventory ?? []) {
    bot.inventory.updateSlot(slot, new Item(itemId(stack.name), stack.count))
    slot += 1
  }

  return { bot, writes, blocks }
}

// --- eat: no food -----------------------------------------------------------

test('eating with no food in the inventory returns {ate:false, reason:"no_food"}', async () => {
  const { bot } = createTestBot({ inventory: [{ name: 'oak_log', count: 1 }] })
  const result = await eat(bot)
  assert.deepEqual(result, { ate: false, reason: 'no_food' })
})

test('an empty inventory also reports no_food', async () => {
  const { bot } = createTestBot()
  const result = await eat(bot)
  assert.deepEqual(result, { ate: false, reason: 'no_food' })
})

// --- eat: success -------------------------------------------------------

test('a successful eat equips the food, consumes it, and reports which item', async () => {
  const { bot, writes } = createTestBot({ inventory: [{ name: 'bread', count: 1 }], food: 15 })
  // Simulate the server's confirmation the moment the real activateItem()
  // would have sent the request -- the actual network round trip bot.consume()
  // is waiting on (see inventory.js's `set_cooldown` handler).
  const originalWrite = bot._client.write
  bot._client.write = (name: string, packet: any) => {
    originalWrite(name, packet)
    if (name === 'use_item') {
      bot._client.emit('set_cooldown', { itemID: bot.heldItem.type })
    }
  }

  const result = await eat(bot)
  assert.deepEqual(result, { ate: true, item: 'bread' })
  assert.ok(writes.some((w) => w.name === 'use_item'), 'bot.consume() must actually activate the held item')
  assert.equal(bot.heldItem?.name, 'bread', 'the food must have been equipped before consuming')
})

// --- eat: food full -------------------------------------------------------

test('eating at full food reports food_full without ever activating the item', async () => {
  const { bot, writes } = createTestBot({ inventory: [{ name: 'bread', count: 1 }], food: 20 })
  const result = await eat(bot)
  assert.deepEqual(result, { ate: false, item: 'bread', reason: 'food_full' })
  // Equipping still happens (that part is unconditional -- see eat()'s doc
  // comment) but the real bot.consume() throws before ever activating the
  // held item, so no use_item packet should have been written.
  assert.ok(writes.every((w) => w.name !== 'use_item'), 'bot.consume() must throw before activating the item at food:20')
})

test('a golden apple bypasses food_full even at food:20 -- real bot.consume() decides this, not this file', async () => {
  const { bot } = createTestBot({ inventory: [{ name: 'golden_apple', count: 1 }], food: 20 })
  const originalWrite = bot._client.write
  bot._client.write = (name: string, packet: any) => {
    originalWrite(name, packet)
    if (name === 'use_item') {
      bot._client.emit('set_cooldown', { itemID: bot.heldItem.type })
    }
  }
  const result = await eat(bot)
  assert.deepEqual(result, { ate: true, item: 'golden_apple' })
})

// --- place: item not held ----------------------------------------------

test('placing an item not in the inventory reports item_not_held', async () => {
  const { bot } = createTestBot({ inventory: [] })
  const result = await place(bot, { x: 1, y: 64, z: 0, item: 'dirt' })
  assert.deepEqual(result, { placed: false, reason: 'item_not_held' })
})

test('canonicalName is applied when checking whether the item is held', async () => {
  const { bot } = createTestBot({ inventory: [{ name: 'dirt', count: 1 }], blocks: { [posKey({ x: 1, y: 63, z: 0 })]: 'block' } })
  const result = await place(bot, { x: 1, y: 64, z: 0, item: 'minecraft:dirt' })
  assert.equal(result.placed, true)
})

// --- place: out of reach -------------------------------------------------

test('placing beyond reach reports out_of_reach without inspecting the target block', async () => {
  const { bot } = createTestBot({ inventory: [{ name: 'dirt', count: 1 }] })
  const result = await place(bot, { x: 100, y: 64, z: 0, item: 'dirt' })
  assert.deepEqual(result, { placed: false, reason: 'out_of_reach' })
})

// --- place: occupied -------------------------------------------------------

test('placing into an already-occupied position reports occupied', async () => {
  const { bot } = createTestBot({
    inventory: [{ name: 'dirt', count: 1 }],
    blocks: { [posKey({ x: 1, y: 64, z: 0 })]: 'block' },
  })
  const result = await place(bot, { x: 1, y: 64, z: 0, item: 'dirt' })
  assert.deepEqual(result, { placed: false, reason: 'occupied' })
})

// --- place: unsupported -----------------------------------------------

test('placing with no solid neighbor to build against reports unsupported', async () => {
  const { bot } = createTestBot({ inventory: [{ name: 'dirt', count: 1 }] })
  const result = await place(bot, { x: 1, y: 64, z: 0, item: 'dirt' })
  assert.deepEqual(result, { placed: false, reason: 'unsupported' })
})

// --- place: success -----------------------------------------------------

test('a successful place against a solid block below reports placed:true', async () => {
  const { bot, writes } = createTestBot({
    inventory: [{ name: 'dirt', count: 1 }],
    blocks: { [posKey({ x: 1, y: 64, z: 0 })]: 'block' },
  })
  const result = await place(bot, { x: 1, y: 65, z: 0, item: 'dirt' })
  assert.deepEqual(result, { placed: true })
  assert.ok(writes.some((w) => w.name === 'block_place'), 'bot.placeBlock() must actually attempt the placement')
  assert.equal(bot.heldItem?.name, 'dirt', 'the item must have been equipped before placing')
})

test('a solid block to the side is used when nothing is below (offset order is a preference, not a requirement)', async () => {
  const { bot } = createTestBot({
    inventory: [{ name: 'dirt', count: 1 }],
    blocks: { [posKey({ x: 2, y: 65, z: 0 })]: 'block' },
  })
  const result = await place(bot, { x: 1, y: 65, z: 0, item: 'dirt' })
  assert.deepEqual(result, { placed: true })
})

test('down wins over a competing solid neighbor above -- REFERENCE_OFFSETS priority order, not just success', async () => {
  // Solid blocks both below (x:1,y:64,z:0) AND above (x:1,y:66,z:0) the
  // target (x:1,y:65,z:0). If the documented "down first" priority is
  // actually honored, the reference block used for the block_place packet
  // must be the one below, not the one above -- a bug that inverts
  // REFERENCE_OFFSETS's target-to-neighbor math (computing `target - offset`
  // against offsets meant for `target + offset`, or vice versa) would still
  // report `placed: true` here since either neighbor is solid enough to
  // build against, but it would pick the wrong one.
  const { bot, writes } = createTestBot({
    inventory: [{ name: 'dirt', count: 1 }],
    blocks: {
      [posKey({ x: 1, y: 64, z: 0 })]: 'block',
      [posKey({ x: 1, y: 66, z: 0 })]: 'block',
    },
  })
  const result = await place(bot, { x: 1, y: 65, z: 0, item: 'dirt' })
  assert.deepEqual(result, { placed: true })

  const placeWrite = writes.find((w) => w.name === 'block_place')
  assert.ok(placeWrite, 'bot.placeBlock() must actually attempt the placement')
  assert.deepEqual(
    { x: placeWrite.packet.location.x, y: placeWrite.packet.location.y, z: placeWrite.packet.location.z },
    { x: 1, y: 64, z: 0 },
    'the reference block must be the one below the target, not the one above',
  )
})

// --- place: not confirmed -------------------------------------------------

test('a placement the server never confirms is reported honestly, not thrown', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { bot } = createTestBot({
    inventory: [{ name: 'dirt', count: 1 }],
    blocks: { [posKey({ x: 1, y: 64, z: 0 })]: 'block' },
    confirmPlacement: false,
  })

  const resultPromise = place(bot, { x: 1, y: 65, z: 0, item: 'dirt' })
  // Let every already-resolved promise in the chain (equip's clickWindow
  // calls, lookAt, the synchronous write) drain before the real `setTimeout`
  // backing mineflayer's `onceWithCleanup` timeout is even registered --
  // ticking before that registration would fire nothing and hang forever.
  // Same technique as task-7's pickup-timeout test (see task-7-report.md).
  await new Promise((resolve) => setImmediate(resolve))
  t.mock.timers.tick(5000)

  const result = await resultPromise
  assert.deepEqual(result, { placed: false, reason: 'place_not_confirmed' })
})
