import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import minecraftData from 'minecraft-data'
// @ts-expect-error -- no types shipped for this deep import; it's the real
// mineflayer craft plugin (recipesFor/recipesAll/craft), injected directly
// onto a fake bot below so recipe discovery runs on genuine prismarine-recipe
// data instead of a hand-written stand-in. See the module doc comment.
import craftPluginInject from 'mineflayer/lib/plugins/craft.js'
import prismarineItemLoader from 'prismarine-item'
import prismarineWindowsLoader from 'prismarine-windows'
import type { Item as PrismarineItem } from 'prismarine-item'
import type { WindowsExports } from 'prismarine-windows'
import { craft } from '../../src/bot/crafting.ts'

/**
 * This suite runs mineflayer's *real* `recipesFor`/`recipesAll`/`craft`
 * (the actual plugin from `mineflayer/lib/plugins/craft.js`) against the
 * *real* `minecraft-data('1.21.4')` registry and a *real* in-memory
 * `prismarine-windows` inventory populated with *real* `prismarine-item`
 * instances. A previous implementation of this exact function was tested
 * against a hand-written fake `recipesFor`, passed two code reviews, and
 * failed on first contact with a real server -- see task-8-brief.md.
 *
 * The only thing simulated is the window-click network round trip inside
 * `bot.clickWindow`: real Minecraft servers confirm each click over the
 * wire, which doesn't exist here. What a click *does* to a window --
 * `Window.acceptClick` -- is real, unmodified prismarine-windows code; the
 * fake only skips the packet write and the wait for the server's reply,
 * applying the click's local effect immediately instead.
 */

const registry = minecraftData('1.21.4')
// Both packages ship a .d.ts declaring an ESM `export default`, but the
// published module is CommonJS (`module.exports = loader`) and their
// default's declared parameter type (a version string) is narrower than
// what the real implementation also accepts (a registry object, used
// here). Boundary casts, matching the precedent in mining.ts for a
// similar tooling/nominal mismatch -- confirmed against the real packages
// at the top of this task's investigation, not guessed.
const loadItem = prismarineItemLoader as unknown as (registry: unknown) => typeof PrismarineItem
const loadWindows = prismarineWindowsLoader as unknown as (registry: unknown) => WindowsExports
const Item = loadItem(registry)
const windows = loadWindows(registry)

function itemId(name: string): number {
  const item = registry.itemsByName[name]
  if (!item) throw new Error(`test setup: unknown item ${name}`)
  return item.id
}

function blockId(name: string): number {
  const block = registry.blocksByName[name]
  if (!block) throw new Error(`test setup: unknown block ${name}`)
  return block.id
}

interface TestBotOptions {
  inventory?: Array<{ name: string; count: number }>
  /** distance from the bot's feet to a crafting table, or undefined for none nearby */
  tableDistance?: number
}

/**
 * A fake bot whose `recipesFor`/`recipesAll`/`craft` are the genuine
 * mineflayer plugin functions (injected below), backed by a genuine
 * in-memory inventory window. `clickWindow` is the only simulated piece --
 * see the module doc comment.
 */
function createTestBot(options: TestBotOptions = {}) {
  const bot = new EventEmitter() as any
  bot.registry = registry
  bot.entity = { position: { x: 0, y: 64, z: 0 } }
  bot.inventory = windows.createWindow(0, 'minecraft:inventory', 'Inventory')
  bot.currentWindow = null

  let slot = bot.inventory.inventoryStart
  for (const stack of options.inventory ?? []) {
    bot.inventory.updateSlot(slot, new Item(itemId(stack.name), stack.count))
    slot += 1
  }

  const tableId = blockId('crafting_table')
  const tablePos = { x: options.tableDistance ?? 0, y: 64, z: 0 }
  bot.findBlocks = () => (options.tableDistance == null ? [] : [tablePos])
  bot.blockAt = (pos: { x: number; y: number; z: number }) => {
    if (options.tableDistance != null && pos === tablePos) {
      return { name: 'crafting_table', position: pos, type: tableId }
    }
    return null
  }

  function activeWindow() {
    return bot.currentWindow ?? bot.inventory
  }

  // --- the one simulated piece: the click round trip ----------------------
  bot.clickWindow = async (slotIndex: number, mouseButton: number, mode: number) => {
    const window = activeWindow()
    const item = slotIndex === -999 ? null : window.slots[slotIndex]
    window.acceptClick({ slot: slotIndex, mouseButton, mode, item })
  }

  async function putSelectedItemRange(start: number, end: number, window: any, fallbackSlot: number | null) {
    while (window.selectedItem) {
      const existing = window.findItemRange(
        start,
        end,
        window.selectedItem.type,
        window.selectedItem.metadata,
        true,
        window.selectedItem.nbt
      )
      if (existing && existing.stackSize !== existing.count) {
        await bot.clickWindow(existing.slot, 0, 0)
        continue
      }
      const empty = window.firstEmptySlotRange(start, end)
      if (empty === null) {
        if (fallbackSlot === null) return
        await bot.clickWindow(fallbackSlot, 0, 0)
        return
      }
      await bot.clickWindow(empty, 0, 0)
    }
  }
  bot.putSelectedItemRange = putSelectedItemRange

  bot.putAway = async (slotIndex: number) => {
    const window = activeWindow()
    await bot.clickWindow(slotIndex, 0, 0)
    await putSelectedItemRange(window.inventoryStart, window.inventoryEnd, window, null)
  }

  // Real mineflayer's container windows (e.g. the 3x3 crafting grid) share
  // the player's inventory through an *overlapping slot range with a fixed
  // offset*, not a shared array: a server 'window_items' packet populates
  // that range when the window opens, and `bot.closeWindow` copies it back
  // into `bot.inventory` when it closes (`copyInventory` in
  // mineflayer/lib/plugins/inventory.js). Both are reproduced here (minus
  // the network) since craft.js relies on that real synchronization.
  function copyOverlap(from: any, to: any) {
    const offset = to.inventoryStart - from.inventoryStart
    for (let i = from.inventoryStart; i < from.inventoryEnd; i++) {
      to.updateSlot(i + offset, from.slots[i])
    }
  }

  bot.activateBlock = async () => {
    const craftingWindow = windows.createWindow(1, 'minecraft:crafting', 'Crafting')
    copyOverlap(bot.inventory, craftingWindow)
    bot.currentWindow = craftingWindow
    queueMicrotask(() => bot.emit('windowOpen', craftingWindow))
  }
  bot.closeWindow = (window: any) => {
    copyOverlap(window, bot.inventory)
    bot.currentWindow = null
  }

  craftPluginInject(bot)
  return bot
}

// --- success: no table needed ---------------------------------------------

test('planks from a log with no table succeeds, reporting the measured delta (4), not the requested minimum', async () => {
  const bot = createTestBot({ inventory: [{ name: 'oak_log', count: 1 }] })
  const result = await craft(bot, { item: 'oak_planks' })
  assert.deepEqual(result, { crafted: true, count: 4 })
})

test('the crafting table itself needs no table', async () => {
  const bot = createTestBot({ inventory: [{ name: 'oak_planks', count: 4 }] })
  const result = await craft(bot, { item: 'crafting_table' })
  assert.equal(result.crafted, true)
  assert.equal(result.count, 1)
})

// --- unknown item -----------------------------------------------------------

test('a name that is not in the registry reports unknown_item', async () => {
  const bot = createTestBot()
  const result = await craft(bot, { item: 'not_a_real_item' })
  assert.deepEqual(result, { crafted: false, count: 0, reason: 'unknown_item' })
})

// --- missing ingredients, table present but irrelevant ----------------------

test('missing_ingredients names the shortfall with need/have when nothing is available', async () => {
  const bot = createTestBot({ inventory: [] })
  const result = await craft(bot, { item: 'oak_planks' })
  assert.equal(result.crafted, false)
  assert.equal(result.reason, 'missing_ingredients')
  assert.deepEqual(result.missing, [{ name: 'oak_log', need: 1, have: 0 }])
})

test('missing_ingredients reports a partial shortfall (some but not enough) accurately', async () => {
  // Sticks: 2 planks -> 4 sticks, no table required. One plank on hand is
  // not enough for even one execution.
  const bot = createTestBot({ inventory: [{ name: 'oak_planks', count: 1 }] })
  const result = await craft(bot, { item: 'stick' })
  assert.equal(result.crafted, false)
  assert.equal(result.reason, 'missing_ingredients')
  assert.deepEqual(result.missing, [{ name: 'oak_planks', need: 2, have: 1 }])
})

// --- no crafting table in reach: the distinguishing case --------------------

test('no_crafting_table_in_reach for a pickaxe when materials are present but no table is nearby', async () => {
  const bot = createTestBot({
    inventory: [
      { name: 'diamond', count: 3 },
      { name: 'stick', count: 2 },
    ],
    // no tableDistance -> none found at all
  })
  const result = await craft(bot, { item: 'diamond_pickaxe' })
  assert.equal(result.crafted, false)
  assert.equal(result.reason, 'no_crafting_table_in_reach')
  assert.equal(result.craftingTable, null)
})

test('a table that exists but is farther than reach still yields no_crafting_table_in_reach, and names its position/distance', async () => {
  const bot = createTestBot({
    inventory: [
      { name: 'diamond', count: 3 },
      { name: 'stick', count: 2 },
    ],
    tableDistance: 10, // found (within the 16-block search), but farther than the 4-block reach
  })
  const result = await craft(bot, { item: 'diamond_pickaxe' })
  assert.equal(result.crafted, false)
  assert.equal(result.reason, 'no_crafting_table_in_reach')
  assert.deepEqual(result.craftingTable, { position: { x: 10, y: 64, z: 0 }, distance: 10 })
})

// --- would an implementation with one merged reason pass these? -----------
// The two tests above and the two below are the same recipe (diamond
// pickaxe: table-only vs. materials-only) with only the failing half
// swapped, so a merged `no_satisfiable_recipe_or_no_crafting_table_in_reach`
// string could never distinguish them -- these fail against that
// implementation while passing against this one.

test('missing_ingredients (not no_crafting_table_in_reach) when a table is in reach but materials are not', async () => {
  const bot = createTestBot({ inventory: [], tableDistance: 2 })
  const result = await craft(bot, { item: 'diamond_pickaxe' })
  assert.equal(result.crafted, false)
  assert.equal(result.reason, 'missing_ingredients')
  assert.ok(Array.isArray(result.missing) && result.missing.length > 0)
})

test('missing_ingredients_and_no_crafting_table_in_reach when both are absent', async () => {
  const bot = createTestBot({ inventory: [] })
  const result = await craft(bot, { item: 'diamond_pickaxe' })
  assert.equal(result.crafted, false)
  assert.equal(result.reason, 'missing_ingredients_and_no_crafting_table_in_reach')
  assert.ok(Array.isArray(result.missing) && result.missing.length > 0)
  assert.equal(result.craftingTable, null)
})

// --- crafting via a table in reach ------------------------------------------

test('a pickaxe crafts successfully via a table that is in reach', async (t) => {
  // mineflayer's real craft.js opens the table window with `once(bot,
  // 'windowOpen')`, which defaults to a 20s timeout backed by a plain
  // `setTimeout` that its own `sleep()` helper never clears once the event
  // wins the race (a leaked-timer bug in the vendored library itself, not
  // this code) -- without mocking it, this single test would hold the
  // suite open for a real 20 seconds even though it passes. Mocking
  // `setTimeout` here makes that timer fake rather than a live OS handle;
  // the windowOpen emission below is a microtask and always wins the race
  // well before the mocked timer would ever need to fire.
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const bot = createTestBot({
    inventory: [
      { name: 'diamond', count: 3 },
      { name: 'stick', count: 2 },
    ],
    tableDistance: 2,
  })
  const result = await craft(bot, { item: 'diamond_pickaxe' })
  assert.equal(result.crafted, true)
  assert.equal(result.count, 1)
})

// --- unknown recipe ----------------------------------------------------------

test('an item with no recipe at all reports no_recipe_for_item', async () => {
  // oak_log is a raw resource with no crafting recipe of its own (it's the
  // ingredient for planks, not a result).
  const bot = createTestBot({ inventory: [{ name: 'oak_log', count: 64 }] })
  const result = await craft(bot, { item: 'oak_log' })
  assert.deepEqual(result, { crafted: false, count: 0, reason: 'no_recipe_for_item' })
})

// --- measured delta, not the requested/execution count ----------------------

test('a partial craft reports the measured delta rather than the requested count', async () => {
  // Two logs on hand would normally satisfy two executions (8 planks), but
  // the simulated window click fails after the first execution's ingredient
  // is consumed -- e.g. a mid-craft desync. craft() must report what
  // actually arrived (4), not the 8 that were requested, and must not lose
  // that partial result just because bot.craft() rejected.
  const bot = createTestBot({ inventory: [{ name: 'oak_log', count: 2 }] })
  let calls = 0
  const realClickWindow = bot.clickWindow
  bot.clickWindow = async (slotIndex: number, mouseButton: number, mode: number) => {
    calls += 1
    if (calls > 6) throw new Error('simulated desync mid-craft')
    return realClickWindow(slotIndex, mouseButton, mode)
  }

  const result = await craft(bot, { item: 'oak_planks', count: 8 })
  assert.equal(result.crafted, true)
  assert.equal(result.count, 4)
  assert.ok(result.count < 8, 'must not report the requested count')
})

// --- craft_failed: a usable recipe that never delivers ----------------------

test('a usable recipe whose click simulation fails from the very first click reports craft_failed', async () => {
  // Same technique as "a partial craft reports the measured delta" above,
  // but arranged so the very first click throws -- nothing is consumed and
  // nothing lands, so the measured delta is 0. bot.craft() itself rejects
  // (its window-open/click sequence never completes), which craft()'s
  // catch-all is required to absorb: the only thing that may determine the
  // outcome is the measured inventory delta, not whether the promise
  // resolved or rejected.
  const bot = createTestBot({ inventory: [{ name: 'oak_log', count: 1 }] })
  bot.clickWindow = async () => {
    throw new Error('simulated desync before any click lands')
  }

  const result = await craft(bot, { item: 'oak_planks' })
  assert.deepEqual(result, { crafted: false, count: 0, reason: 'craft_failed' })
})

test('canonicalName is applied to the requested item name', async () => {
  const bot = createTestBot({ inventory: [{ name: 'oak_log', count: 1 }] })
  const result = await craft(bot, { item: 'minecraft:Oak Planks' })
  assert.equal(result.crafted, true)
  assert.equal(result.count, 4)
})
