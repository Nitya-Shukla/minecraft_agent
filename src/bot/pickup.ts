import type { Bot } from 'mineflayer'
import pathfinderPkg from 'mineflayer-pathfinder'
import type { ItemStack, Vec3Like } from './types.ts'

const { goals } = pathfinderPkg
const { GoalFollow } = goals

/** How far a dropped item can scatter and still be worth walking to. */
const PICKUP_SEARCH_RADIUS = 16

/**
 * Chosen to comfortably cover walking a handful of blocks to a nearby drop
 * at normal move speed plus pathfinding overhead, without letting an
 * unreachable or despawned drop hang the `mine()` call. Pickup is
 * best-effort: timing out here still reports `mined: true`.
 */
const PICKUP_TIMEOUT_MS = 3000

function distance(a: Vec3Like, b: Vec3Like): number {
  return Math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)
}

function inventorySnapshot(bot: Bot): Map<string, number> {
  const snapshot = new Map<string, number>()
  for (const item of bot.inventory.items()) {
    snapshot.set(item.name, (snapshot.get(item.name) ?? 0) + item.count)
  }
  return snapshot
}

/** Only positive deltas count -- a drop makes items appear, never disappear. */
function inventoryDelta(before: Map<string, number>, after: Map<string, number>): ItemStack[] {
  const gained: ItemStack[] = []
  for (const [name, count] of after) {
    const delta = count - (before.get(name) ?? 0)
    if (delta > 0) gained.push({ name, count: delta })
  }
  return gained
}

/**
 * Nearest dropped-item entity within pickup range, or undefined. Follows
 * the same "one bad entity must not take down the snapshot" discipline as
 * `perception.ts`'s `collectEntities`: indexing `bot.entities` can produce
 * `undefined`, and an entity mid-spawn/despawn can be missing `position`.
 */
function findNearestItemEntity(bot: Bot, near: Vec3Like) {
  let best: Bot['entities'][string] | undefined
  let bestDistance = PICKUP_SEARCH_RADIUS
  for (const key of Object.keys(bot.entities)) {
    const entity = bot.entities[key]
    if (!entity || entity.name !== 'item' || !entity.position) continue
    const d = distance(near, entity.position)
    if (d <= bestDistance) {
      best = entity
      bestDistance = d
    }
  }
  return best
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/**
 * Walks onto whatever the just-mined block dropped and returns the
 * measured inventory gain. Mining a block and *having* it are the same
 * operation to any caller -- a block mined from a stance where the drop
 * scatters out of pickup range must not silently report success with an
 * empty hand, and a drop that was never actually collected must never be
 * invented. Best-effort and timeout-guarded: an unreachable or despawned
 * drop must not hang the `mine()` call.
 */
export async function collectDrop(bot: Bot, near: Vec3Like): Promise<ItemStack[]> {
  const before = inventorySnapshot(bot)
  const drop = findNearestItemEntity(bot, near)
  if (drop) {
    const goal = new GoalFollow(drop, 0)
    try {
      await Promise.race([bot.pathfinder.goto(goal), delay(PICKUP_TIMEOUT_MS)])
    } catch {
      // Unreachable, despawned mid-walk, or preempted -- fall through and
      // report whatever inventory gain actually happened, honestly.
    }
  }
  const after = inventorySnapshot(bot)
  return inventoryDelta(before, after)
}
