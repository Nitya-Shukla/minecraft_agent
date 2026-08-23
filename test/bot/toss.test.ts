import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import minecraftData from 'minecraft-data'
// @ts-expect-error -- no types shipped for these deep imports; they are the
// real mineflayer plugins (bot.transfer, bot.toss), injected directly onto a
// fake bot below so tossing runs genuine plugin logic instead of a
// hand-written stand-in -- same rationale as consume.test.ts's doc comment.
import inventoryPluginInject from 'mineflayer/lib/plugins/inventory.js'
// @ts-expect-error -- see above
import simpleInventoryPluginInject from 'mineflayer/lib/plugins/simple_inventory.js'
import prismarineItemLoader from 'prismarine-item'
import type { Item as PrismarineItem } from 'prismarine-item'
import { toss } from '../../src/bot/toss.ts'

/**
 * Mirrors consume.test.ts's boundary: real `bot.transfer`/`bot.toss` (from
 * mineflayer's own `inventory.js`/`simple_inventory.js`) against a real
 * `minecraft-data('1.21.4')` registry and a real in-memory `bot.inventory`.
 * `bot._client.write` is a no-op recorder -- no server round trip is ever
 * really made -- and `bot.inventory`'s own `acceptClick` (real, unmodified
 * plugin code) is what actually moves the count between slots.
 */

const registry = minecraftData('1.21.4')
const loadItem = prismarineItemLoader as unknown as (registry: unknown) => typeof PrismarineItem
const Item = loadItem(registry)

function itemId(name: string): number {
  const item = registry.itemsByName[name]
  if (!item) throw new Error(`test setup: unknown item ${name}`)
  return item.id
}

function createTestBot(inventory: Array<{ name: string; count: number }> = []) {
  const bot = new EventEmitter() as any
  bot.registry = registry
  bot.version = '1.21.4'
  bot.supportFeature = registry.supportFeature.bind(registry)
  bot.entity = { position: { x: 0, y: 64, z: 0 }, yaw: 0, pitch: 0 }
  bot.game = { gameMode: 'survival' }

  const writes: Array<{ name: string; packet: any }> = []
  bot._client = new EventEmitter()
  bot._client.write = (name: string, packet: any) => {
    writes.push({ name, packet })
  }

  inventoryPluginInject(bot, { hideErrors: false })
  simpleInventoryPluginInject(bot)

  let slot = bot.inventory.inventoryStart
  for (const stack of inventory) {
    bot.inventory.updateSlot(slot, new Item(itemId(stack.name), stack.count))
    slot += 1
  }

  return { bot, writes }
}

test('tossing an unrecognized item name reports unknown_item without touching the network', async () => {
  const { bot, writes } = createTestBot([{ name: 'dirt', count: 1 }])
  const result = await toss(bot, { item: 'not_a_real_item' })
  assert.deepEqual(result, { tossed: false, count: 0, reason: 'unknown_item' })
  assert.equal(writes.length, 0)
})

test('tossing an item not held reports item_not_held without touching the network', async () => {
  const { bot, writes } = createTestBot([{ name: 'dirt', count: 1 }])
  const result = await toss(bot, { item: 'oak_log' })
  assert.deepEqual(result, { tossed: false, count: 0, reason: 'item_not_held' })
  assert.equal(writes.length, 0)
})

test('an empty inventory also reports item_not_held', async () => {
  const { bot } = createTestBot([])
  const result = await toss(bot, { item: 'dirt' })
  assert.deepEqual(result, { tossed: false, count: 0, reason: 'item_not_held' })
})

test('canonicalName is applied when checking whether the item is held', async () => {
  const { bot } = createTestBot([{ name: 'dirt', count: 3 }])
  const result = await toss(bot, { item: 'minecraft:dirt' })
  assert.deepEqual(result, { tossed: true, count: 3 })
})

test('tossing with no count given drops the entire held stack', async () => {
  const { bot, writes } = createTestBot([{ name: 'dirt', count: 5 }])
  const result = await toss(bot, { item: 'dirt' })
  assert.deepEqual(result, { tossed: true, count: 5 })
  assert.equal(bot.inventory.count(itemId('dirt'), null), 0)
  assert.ok(writes.some((w) => w.name === 'window_click'), 'bot.toss() must actually attempt the drop')
})

test('a count below the held amount tosses exactly that many, leaving the rest held', async () => {
  const { bot } = createTestBot([{ name: 'dirt', count: 5 }])
  const result = await toss(bot, { item: 'dirt', count: 2 })
  assert.deepEqual(result, { tossed: true, count: 2 })
  assert.equal(bot.inventory.count(itemId('dirt'), null), 3)
})

test('a requested count above what is held is clamped to the real held amount, not silently reported as full success on a bogus number', async () => {
  const { bot } = createTestBot([{ name: 'dirt', count: 2 }])
  const result = await toss(bot, { item: 'dirt', count: 99 })
  assert.deepEqual(result, { tossed: true, count: 2 })
  assert.equal(bot.inventory.count(itemId('dirt'), null), 0)
})

test('a non-positive requested count falls back to tossing the whole stack, not zero', async () => {
  const { bot } = createTestBot([{ name: 'dirt', count: 4 }])
  const result = await toss(bot, { item: 'dirt', count: 0 })
  assert.deepEqual(result, { tossed: true, count: 4 })
})

test('a throw from bot.toss() (e.g. item vanished mid-click) is reported honestly, not thrown', async () => {
  const { bot } = createTestBot([{ name: 'dirt', count: 1 }])
  bot.toss = async () => {
    throw new Error('simulated desync: item no longer in expected slot')
  }
  const result = await toss(bot, { item: 'dirt' })
  assert.deepEqual(result, { tossed: false, count: 0, reason: 'toss_failed' })
  assert.equal(bot.inventory.count(itemId('dirt'), null), 1, 'inventory must be unchanged after a failed toss')
})
