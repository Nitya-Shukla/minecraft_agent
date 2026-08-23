import type { Bot } from 'mineflayer'
import { Vec3 } from 'vec3'
import { moveTo as realMoveTo } from '../bot/movement.ts'
import { eat as realEat, place as realPlace, type EatResult, type PlaceResult } from '../bot/consume.ts'
import { AIR_NAMES } from '../bot/perception.ts'
import { HP_DROP_THRESHOLD, type TriggerName } from './triggers.ts'
import type { WorldState, Vec3Like, MoveResult } from '../bot/types.ts'

export interface MitigationResult { action: string; result?: unknown }

/**
 * `moveTo`/`eat`/`place` are injected rather than called directly so this
 * module's own tests can exercise the *mitigation logic* (which target,
 * which item, which order) with simple stand-ins, instead of re-proving
 * pathfinder/inventory/network behaviour that movement.test.ts and
 * consume.test.ts already cover in depth. Defaults wire up the real
 * functions for production use.
 */
export interface MitigationDeps {
  moveTo: (bot: Bot, p: Vec3Like) => Promise<MoveResult>
  eat: (bot: Bot) => Promise<EatResult>
  place: (bot: Bot, p: Vec3Like & { item: string }) => Promise<PlaceResult>
}

export const defaultMitigationDeps: MitigationDeps = { moveTo: realMoveTo, eat: realEat, place: realPlace }

/** How far, in blocks, a flee target sits from the bot's current position. */
const FLEE_DISTANCE = 8

/**
 * How far up to scan for real air before giving up and aiming at the top
 * of the scan anyway. A blind fixed-height offset (the previous approach)
 * assumes a shallow body of water: in anything deeper than that offset,
 * the computed target is still submerged, `moveTo` "succeeds" at reaching
 * a point that never surfaces, drowning keeps firing, and the reflex
 * recomputes the identical blind target every tick -- observed live as the
 * bot sinking in place while repeatedly "trying" to surface. Scanning for
 * the actual first non-liquid block above the bot, the same technique
 * `distanceToGroundBelow` (perception.ts) already uses downward for solid
 * ground, fixes this by construction: the target is real air, not a guess.
 * 32 covers any ocean/cave-lake depth in normal generation; the fallback
 * (scan exhausted, still submerged) is honest failure via `moveTo`'s own
 * result, not silence.
 */
const MAX_SURFACE_SCAN_BLOCKS = 32

/**
 * Direction and distance to flee, given the current position and (if any)
 * the nearest hostile. `ws.nearbyHostiles` is nearest-first (Task 5), so
 * `[0]` is always the relevant threat when one exists.
 *
 * `lowHpCombat` can fire from a sudden health drop with no hostile inside
 * `HOSTILE_TRIGGER_RADIUS` at all (e.g. a projectile, or a hit landed the
 * tick before the attacker closed distance) -- there is no known threat
 * direction to flee from in that case. Rather than throw or divide by
 * zero, this falls back to a fixed heading (+x) so the bot still moves
 * away from wherever it currently is instead of freezing in place.
 */
function fleeTarget(ws: WorldState): Vec3Like {
  const from = ws.position
  const nearest = ws.nearbyHostiles[0]
  let dx = nearest ? from.x - nearest.position.x : 1
  let dz = nearest ? from.z - nearest.position.z : 0
  const horizontalDistance = Math.sqrt(dx * dx + dz * dz)
  if (horizontalDistance < 1e-6) {
    // Directly on top of the hostile (or some other degenerate reading):
    // any direction is an improvement over standing still.
    dx = 1
    dz = 0
  } else {
    const scale = FLEE_DISTANCE / horizontalDistance
    dx *= scale
    dz *= scale
  }
  return { x: from.x + dx, y: from.y, z: from.z + dz }
}

/**
 * Scans straight up from the bot's feet for the first block that is
 * genuinely air (not water, not the water's own surface tension -- `water`
 * blocks are non-solid but are not in `AIR_NAMES`), and targets that. Never
 * throws: `bot.blockAt` returning null (unloaded chunk) is treated the same
 * as "not air yet, keep scanning", matching this codebase's established
 * convention (see perception.ts's own null handling).
 */
function surfaceTarget(bot: Bot, ws: WorldState): Vec3Like {
  const from = ws.position
  for (let dy = 1; dy <= MAX_SURFACE_SCAN_BLOCKS; dy++) {
    const block = bot.blockAt(new Vec3(from.x, from.y + dy, from.z))
    if (block && AIR_NAMES.has(block.name)) return { x: from.x, y: from.y + dy, z: from.z }
  }
  return { x: from.x, y: from.y + MAX_SURFACE_SCAN_BLOCKS, z: from.z }
}

function belowTarget(ws: WorldState): Vec3Like {
  const from = ws.position
  return { x: from.x, y: from.y - 1, z: from.z }
}

/**
 * The first inventory item that is also a real placeable block, per the
 * registry rather than a hand-picked list. `bot.registry.blocksByName` is
 * keyed by exactly the same name mineflayer's items use for their block
 * form (e.g. `dirt`, `cobblestone`) -- a name present in `itemsByName` but
 * absent from `blocksByName` (food, tools, ingots, sticks, ...) cannot be
 * placed as a world block at all, which is exactly the filter this
 * mitigation needs: something that will catch a fall, not just anything
 * held. This mirrors `place()`'s own reliance on the registry
 * (`consume.ts`) rather than reimplementing "which items are blocks".
 */
export function findPlaceableItem(bot: Bot): string | null {
  const item = bot.inventory.items().find((i) => bot.registry.blocksByName[i.name] != null)
  return item ? item.name : null
}

async function mitigateHostileNearby(bot: Bot, ws: WorldState, deps: MitigationDeps): Promise<MitigationResult> {
  const result = await deps.moveTo(bot, fleeTarget(ws))
  return { action: 'flee', result }
}

/**
 * Real Minecraft depletes air at 20 ticks/second while submerged -- a bot
 * observed at ~50 ticks of air can hit 0 and start taking damage in under
 * three seconds. `moveTo` (the previous approach) goes through
 * mineflayer-pathfinder's full A* search before the bot moves at all;
 * observed live, that search-plus-swim latency does not reliably beat that
 * budget, and the bot drowned with the *correct* surface target computed
 * but never reached in time. This holds the bot's own `jump` control
 * directly instead -- the same input a real player mashes to swim upward
 * -- which mineflayer's physics applies on the very next tick with zero
 * search overhead, exactly like a player treading water. `surfaceTarget`
 * still matters for knowing whether real air actually exists within reach
 * (an air position under a solid ceiling would need pathfinding to route
 * around it, which this deliberately does not attempt -- open water with
 * air somewhere above is the case this must win, and does not need routing
 * at all: holding jump rises straight up through open water on its own).
 * `bot.setControlState` never throws for a valid control name, but this is
 * wrapped defensively anyway since a physical control call failing must
 * never crash the reflex loop the way an uncaught throw would.
 */
async function mitigateDrowning(bot: Bot, ws: WorldState): Promise<MitigationResult> {
  try {
    bot.setControlState('jump', true)
  } catch (err) {
    return { action: 'swim-up', result: { error: err instanceof Error ? err.message : String(err) } }
  }
  return { action: 'swim-up', result: { target: surfaceTarget(bot, ws) } }
}

async function mitigateHunger(bot: Bot, deps: MitigationDeps): Promise<MitigationResult> {
  const result = await deps.eat(bot)
  return { action: 'eat', result }
}

async function mitigateFalling(bot: Bot, ws: WorldState, deps: MitigationDeps): Promise<MitigationResult> {
  const item = findPlaceableItem(bot)
  if (!item) return { action: 'place-below', result: { placed: false, reason: 'no_placeable_block' } }
  const result = await deps.place(bot, { ...belowTarget(ws), item })
  return { action: 'place-below', result }
}

/**
 * "Low HP with no sudden drop resolves to eat-then-flee; a sudden drop
 * flees immediately (stopping to eat under attack is wrong)" -- the exact
 * behavioural rule from the brief. `droppedSharply` reuses
 * `HP_DROP_THRESHOLD` from `triggers.ts`, the same constant `isLowHpCombat`
 * used to decide whether *this* trigger fired at all, so "sudden" here can
 * never disagree with "sudden" there.
 */
async function mitigateLowHpCombat(
  bot: Bot,
  ws: WorldState,
  previousHealth: number | null,
  deps: MitigationDeps
): Promise<MitigationResult> {
  const droppedSharply = previousHealth !== null && previousHealth - ws.health > HP_DROP_THRESHOLD
  if (droppedSharply) {
    const result = await deps.moveTo(bot, fleeTarget(ws))
    return { action: 'flee', result }
  }
  const eatResult = await deps.eat(bot)
  const fleeResult = await deps.moveTo(bot, fleeTarget(ws))
  return { action: 'eatThenFlee', result: { eat: eatResult, flee: fleeResult } }
}

/**
 * One mitigation per `TriggerName`, never throwing. `previousHealth` is
 * how the "sudden drop vs. sustained low HP" distinction reaches
 * `lowHpCombat`'s mitigation: `detect()` already computed this exact
 * comparison to decide whether to fire at all (see `triggers.ts`), but it
 * only returns a trigger *name*, not which branch fired. Rather than
 * inventing a second `WorldState`-shaped channel to smuggle that through,
 * `mitigate` takes the same `previousHealth` the trigger layer already
 * uses as an explicit (optional, default `null`) fourth argument -- a
 * caller passing only `(bot, trigger, ws)` still compiles and behaves
 * exactly as if no drop had happened (the conservative eat-then-flee
 * branch), so the brief's three-argument shape keeps working; the
 * `ReflexRunner`, which already owns `previousHealth` across ticks for
 * `detect()`, is the one caller that supplies it for real.
 *
 * `deps` is a second optional argument (defaulting to the real
 * `moveTo`/`eat`/`place`) purely for testability -- see `MitigationDeps`.
 *
 * Every branch is wrapped in one try/catch: `moveTo`/`eat`/`place`
 * themselves already return honest results for expected failures (no
 * food, unsupported placement, ...), so this only ever fires on a genuine
 * exception (a thrown network/programming error), and is exercised by a
 * dedicated test rather than left as an untested catch-all (see
 * task-8-report.md's lesson about exactly that gap).
 */
export async function mitigate(
  bot: Bot,
  trigger: TriggerName,
  ws: WorldState,
  previousHealth: number | null = null,
  deps: MitigationDeps = defaultMitigationDeps
): Promise<MitigationResult> {
  try {
    switch (trigger) {
      case 'hostileNearby':
        return await mitigateHostileNearby(bot, ws, deps)
      case 'drowning':
        return await mitigateDrowning(bot, ws)
      case 'hunger':
        return await mitigateHunger(bot, deps)
      case 'falling':
        return await mitigateFalling(bot, ws, deps)
      case 'lowHpCombat':
        return await mitigateLowHpCombat(bot, ws, previousHealth, deps)
    }
  } catch (err) {
    return { action: 'mitigation_error', result: { trigger, error: err instanceof Error ? err.message : String(err) } }
  }
}
