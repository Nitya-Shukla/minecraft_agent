import type { Bot } from 'mineflayer'
import type { Block } from 'prismarine-block'
import type { Vec3 } from 'vec3'
import { canonicalName } from './names.ts'
import { diagnoseCraftFailure } from './craft-diagnosis.ts'
import type { CraftResult, Vec3Like } from './types.ts'

const DEFAULT_COUNT = 1

/**
 * How close a crafting table must be to actually use it. Matches the
 * `GoalLookAtBlock` reach `mining.ts` uses for the same kind of
 * block-interaction distance.
 */
const TABLE_REACH = 4

/**
 * How far to search before concluding there is no table anywhere nearby,
 * rather than merely "farther than reach". Matches `notable.ts`'s "nearby"
 * scan radius -- wide enough to tell a caller "there's one 10 blocks away"
 * instead of a flat "none", which is the entire point of searching for the
 * table independently of recipe satisfiability (see task-8-brief.md).
 */
const TABLE_SEARCH_RADIUS = 16

/** How many candidate positions to pull back before picking the nearest --
 *  `bot.findBlocks` does not promise its results are sorted (see the same
 *  note in `perception.ts`), so more than one is requested and sorted here. */
const TABLE_SEARCH_COUNT = 16

function toVec3Like(v: Vec3Like): Vec3Like {
  return { x: v.x, y: v.y, z: v.z }
}

function distance(a: Vec3Like, b: Vec3Like): number {
  return Math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)
}

interface NearbyTable {
  block: Block
  position: Vec3Like
  distance: number
}

/**
 * Nearest crafting table within `TABLE_SEARCH_RADIUS`, found independently
 * of whether the item being crafted needs one at all. Diagnosing "no table
 * in reach" apart from "ingredients missing" requires knowing this
 * regardless of recipe satisfiability -- that independence is the fix for
 * the merged failure string this task replaces.
 */
function findNearbyCraftingTable(bot: Bot, feet: Vec3): NearbyTable | null {
  const tableId = bot.registry.blocksByName.crafting_table?.id
  if (tableId == null) return null

  const positions = bot.findBlocks({
    point: feet,
    matching: [tableId],
    maxDistance: TABLE_SEARCH_RADIUS,
    count: TABLE_SEARCH_COUNT,
  })

  let best: NearbyTable | null = null
  for (const pos of positions) {
    const block = bot.blockAt(pos)
    if (!block) continue
    const d = distance(feet, pos)
    if (!best || d < best.distance) best = { block, position: toVec3Like(pos), distance: d }
  }
  return best
}

function normalizeCount(count: number | undefined): number {
  if (count == null || !Number.isFinite(count) || count < 1) return DEFAULT_COUNT
  return Math.floor(count)
}

/** Sum of an item's count across the whole inventory. Used both to size a
 *  craft and, before/after, to measure what actually arrived. */
function countItem(bot: Bot, id: number): number {
  return bot.inventory.count(id, null)
}

/**
 * Crafts `params.item`, reporting the measured inventory delta rather than
 * the requested count -- `bot.craft`'s own `count` parameter is recipe
 * *executions*, not output items (one execution of the plank recipe yields
 * four planks), so trusting it would misreport exactly the cases that
 * matter most.
 *
 * Planks, sticks and the crafting table itself need no table (verified live
 * from an inventory of nothing but logs -- see task-8-brief.md); nothing
 * here special-cases them, because a nearby table is looked for regardless
 * of the item and only actually required when a recipe's own
 * `requiresTable` says so.
 *
 * On failure, `reason` distinguishes a missing recipe, missing ingredients,
 * a missing table, and both at once -- see `craft-diagnosis.ts` for why
 * that distinction, rather than one merged string, is the entire point of
 * this function.
 */
export async function craft(bot: Bot, params: { item: string; count?: number }): Promise<CraftResult> {
  const desired = normalizeCount(params.count)
  const itemDef = bot.registry.itemsByName[canonicalName(params.item)]
  if (!itemDef) return { crafted: false, count: 0, reason: 'unknown_item' }

  const itemId = itemDef.id
  // `true` bypasses recipesAll's own table gate, so this is simply every
  // recipe that exists for this item at all -- the fixed candidate set
  // diagnosis classifies below if nothing here turns out usable.
  const allRecipes = bot.recipesAll(itemId, null, true)
  if (allRecipes.length === 0) return { crafted: false, count: 0, reason: 'no_recipe_for_item' }

  const feet = bot.entity.position
  const nearTable = findNearbyCraftingTable(bot, feet)
  const inReach = nearTable !== null && nearTable.distance <= TABLE_REACH
  const tableArg = inReach ? nearTable.block : undefined
  const craftingTableInfo = nearTable ? { position: nearTable.position, distance: nearTable.distance } : null

  // The real, inventory- and table-aware satisfiability check: whatever
  // recipesFor returns here is both craftable right now and reachable
  // right now.
  const usable = bot.recipesFor(itemId, null, desired, tableArg ?? null)
  if (usable.length === 0) {
    return diagnoseCraftFailure({ bot, recipes: allRecipes, desired, inReach, craftingTable: craftingTableInfo })
  }

  // `usable.length === 0` was handled above, so this index exists;
  // `noUncheckedIndexedAccess` just can't see that from the length check.
  const recipe = usable[0]!
  const craftCount = Math.ceil(desired / recipe.result.count)
  const before = countItem(bot, itemId)
  try {
    await bot.craft(recipe, craftCount, tableArg)
  } catch {
    // bot.craft resolving or throwing proves nothing about what actually
    // landed in the inventory -- the same caution mining.ts and pickup.ts
    // give their own async steps. The measured delta below is the only
    // thing this reports, whether or not this settles cleanly.
  }
  const gained = countItem(bot, itemId) - before

  if (gained > 0) return { crafted: true, count: gained }
  return { crafted: false, count: 0, reason: 'craft_failed' }
}
