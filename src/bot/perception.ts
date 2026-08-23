import type { Bot } from 'mineflayer'
import { Vec3 } from 'vec3'
import { canonicalName } from './names.ts'
import { notableBlocks, NOTABLE_CACHE_TTL_MS } from './notable.ts'
import type { WorldState, FindBlocksResult, BlockRef, EntityRef, ItemStack, Vec3Like } from './types.ts'

export { NOTABLE_CACHE_TTL_MS }

const DEFAULT_RADIUS = 32
const MIN_RADIUS = 1
const MAX_RADIUS = 64
const DEFAULT_COUNT = 16
const MIN_COUNT = 1
const MAX_COUNT = 256

/**
 * How far down `standingOn`/`distanceToGroundBelow` will scan looking for
 * solid ground under a falling bot. Bounded so a bot over a superflat void
 * or the world's bottom doesn't scan forever.
 */
const MAX_GROUND_SCAN = 32

/** Names that never count as "something to stand on". */
export const AIR_NAMES = new Set(['air', 'cave_air', 'void_air'])

const HOSTILE_KIND = 'Hostile mobs'

/**
 * Clamps into [min, max], falling back to `fallback` for any non-finite
 * input (NaN, +/-Infinity) rather than propagating it. `Number("garbage")`
 * and arithmetic mistakes both produce NaN, and `Math.min`/`Math.max`
 * silently pass NaN straight through -- a garbage `count` must not
 * silently turn "here are your blocks" into "found nothing" with no
 * `unknownNames` entry to explain why.
 */
function clamp(value: number, fallback: number, min: number, max: number): number {
  const v = Number.isFinite(value) ? value : fallback
  return Math.min(max, Math.max(min, v))
}

function distance(a: Vec3Like, b: Vec3Like): number {
  return Math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)
}

function toVec3Like(v: Vec3Like): Vec3Like {
  return { x: v.x, y: v.y, z: v.z }
}

export function findBlocks(
  bot: Bot,
  params: { names: string | string[]; radius?: number; count?: number }
): FindBlocksResult {
  const radius = clamp(params.radius ?? DEFAULT_RADIUS, DEFAULT_RADIUS, MIN_RADIUS, MAX_RADIUS)
  const count = clamp(params.count ?? DEFAULT_COUNT, DEFAULT_COUNT, MIN_COUNT, MAX_COUNT)
  const rawNames = Array.isArray(params.names) ? params.names : [params.names]

  // Unknown names are collected, never thrown: a caller that invented a
  // block name can only correct itself if told which name it got wrong.
  const ids = new Set<number>()
  const unknownNames: string[] = []
  for (const raw of rawNames) {
    const known = bot.registry.blocksByName[canonicalName(raw)]
    if (!known) {
      unknownNames.push(raw)
      continue
    }
    ids.add(known.id)
  }
  if (ids.size === 0) return { blocks: [], unknownNames }

  const feet = bot.entity.position
  const positions = bot.findBlocks({ point: feet, matching: [...ids], maxDistance: radius, count })

  const blocks: BlockRef[] = []
  for (const pos of positions) {
    const block = bot.blockAt(pos)
    if (!block) continue
    blocks.push({ name: block.name, position: toVec3Like(pos), distance: distance(feet, pos) })
  }
  // Sorted here rather than trusted from bot.findBlocks: this is the only
  // guarantee callers get, and it must hold even if the search order or a
  // distance the library hands back is wrong.
  blocks.sort((a, b) => a.distance - b.distance)

  return { blocks: blocks.slice(0, count), unknownNames }
}

/**
 * The block directly under the bot's feet, or null in air. Distinguishing
 * "on land" from "on leaves" from "midair" was undecidable in the previous
 * system and cost hours of misdiagnosis when the bot quietly lived on a
 * tree canopy.
 */
function standingOn(bot: Bot, feet: Vec3Like): string | null {
  try {
    const below = bot.blockAt(new Vec3(feet.x, feet.y - 1, feet.z))
    if (!below || AIR_NAMES.has(below.name)) return null
    return below.name
  } catch {
    return null
  }
}

function distanceToGroundBelow(bot: Bot, feet: Vec3Like): number | null {
  try {
    for (let dy = 1; dy <= MAX_GROUND_SCAN; dy++) {
      const block = bot.blockAt(new Vec3(feet.x, feet.y - dy, feet.z))
      if (block && !AIR_NAMES.has(block.name)) return dy - 1
    }
  } catch {
    return null
  }
  return null
}

/**
 * `bot.entities` can hold an entity with no `position`: spawn packets
 * arrive before the position packet that follows them, and an entity being
 * removed can be observed mid-teardown. Calling `.position` math on one
 * throws, and this is the only perception path, so one bad entity must not
 * take down the whole snapshot. Filtering happens before any mapping.
 */
function collectEntities(bot: Bot, feet: Vec3Like): { all: EntityRef[]; hostiles: EntityRef[] } {
  const all: EntityRef[] = []
  const hostiles: EntityRef[] = []
  for (const key of Object.keys(bot.entities)) {
    const entity = bot.entities[key]
    if (!entity || !entity.position || entity === bot.entity) continue
    const ref: EntityRef = {
      name: entity.name ?? entity.username ?? entity.displayName ?? 'unknown',
      position: toVec3Like(entity.position),
      distance: distance(feet, entity.position),
    }
    all.push(ref)
    if (entity.kind === HOSTILE_KIND) hostiles.push(ref)
  }
  all.sort((a, b) => a.distance - b.distance)
  hostiles.sort((a, b) => a.distance - b.distance)
  return { all, hostiles }
}

export function worldState(bot: Bot): WorldState {
  const feet = bot.entity.position
  const inventory: ItemStack[] = bot.inventory.items().map((item) => ({ name: item.name, count: item.count }))
  const { all: nearbyEntities, hostiles: nearbyHostiles } = collectEntities(bot, feet)

  return {
    position: toVec3Like(feet),
    health: bot.health,
    food: bot.food,
    air: bot.oxygenLevel,
    isOnGround: bot.entity.onGround,
    velocityY: bot.entity.velocity.y,
    distanceToGroundBelow: distanceToGroundBelow(bot, feet),
    standingOn: standingOn(bot, feet),
    inventory,
    notableBlocks: notableBlocks(bot),
    nearbyEntities,
    nearbyHostiles,
  }
}
