import type { WorldState } from '../bot/types.ts'

/**
 * The five reflex triggers this bot reacts to. Each is a pure predicate
 * over a `WorldState` snapshot -- no bot handle, no IO, no async. That is
 * the main structural win over the previous reflex implementation: every
 * case in the test suite is a one-line `WorldState` construction plus an
 * assertion, with no fakes or mocks needed at all.
 */
export type TriggerName = 'drowning' | 'falling' | 'lowHpCombat' | 'hostileNearby' | 'hunger'

/** A hostile at or within this many blocks counts as "nearby". */
export const HOSTILE_TRIGGER_RADIUS = 4

/** More than this many empty blocks below the feet counts as "falling". */
const FALLING_DEPTH_BLOCKS = 3

/**
 * A single-observation health drop bigger than this counts as combat
 * damage. Exported so `reflex/mitigations.ts` can classify the exact same
 * "sudden drop" condition `isLowHpCombat` already used to fire the trigger
 * in the first place, rather than defining a second threshold that could
 * drift out of sync with this one.
 */
export const HP_DROP_THRESHOLD = 4

/** Below this absolute health, danger fires regardless of trend. */
const LOW_HP_THRESHOLD = 6

/** Below this air level, suffocation is close enough to act on now. */
const AIR_THRESHOLD = 5

/** Below this food level, hunger is worth interrupting for. */
const FOOD_THRESHOLD = 6

/**
 * Highest-priority first. `detect()` returns the first trigger in this
 * order whose predicate holds, so this order is a judgment call about
 * which danger is most urgent when several are true at once.
 *
 * Rationale, ordered by how little time there is before the harm becomes
 * irreversible:
 *
 *  1. drowning      - the air bar keeps draining on its own; once it hits
 *                      0, suffocation damage starts immediately with no
 *                      window to recover by continuing whatever the bot is
 *                      doing. There is no partial-safety state here (you
 *                      are either breathing or you are not), which makes
 *                      it the least tolerant of delay.
 *  2. falling       - if the bot is already airborne, descending, with no
 *                      ground in range, the only tick that matters is this
 *                      one: a block placed or a path changed now can avert
 *                      the landing, but waiting even one more observation
 *                      cannot undo a fall already in progress.
 *  3. lowHpCombat   - health is already low, or just took a big hit. The
 *                      next single hit could kill, but unlike the two
 *                      triggers above, nothing forces the bot to act on
 *                      literally this tick -- there is at least one more
 *                      observation's worth of runway.
 *  4. hostileNearby - preventative rather than reactive: a hostile being
 *                      close does not mean damage is currently being
 *                      taken, so this is less urgent than any active
 *                      damage/suffocation/fall state, but still worth
 *                      pre-empting hunger for.
 *  5. hunger        - by far the slowest-acting: a low food bar takes many
 *                      minutes to translate into actual health loss, so it
 *                      only wins when nothing else is going on.
 */
export const TRIGGER_PRIORITY: readonly TriggerName[] = [
  'drowning',
  'falling',
  'lowHpCombat',
  'hostileNearby',
  'hunger',
]

function isDrowning(ws: WorldState): boolean {
  return ws.air < AIR_THRESHOLD
}

/**
 * "Falling more than 3 blocks with nothing below." `distanceToGroundBelow`
 * alone is not enough evidence: a bot at the top of a jump arc can also
 * have no ground found within scan range (`null`) while it has not
 * actually started falling yet. Gravity means `velocityY` is exactly 0 (or
 * still positive, on the way up) at the peak of a jump, and only goes
 * negative on the tick after the peak -- so requiring `velocityY < 0`, no
 * epsilon needed, is precisely "gravity has started pulling it down", and
 * that alone excludes the peak-of-arc tick without inventing a threshold.
 * `isOnGround` is also required so a grounded bot standing at the lip of a
 * shaft (ground found nowhere below, but feet planted) does not fire.
 */
function isFalling(ws: WorldState): boolean {
  const nothingBelow =
    ws.distanceToGroundBelow === null || ws.distanceToGroundBelow > FALLING_DEPTH_BLOCKS
  return !ws.isOnGround && ws.velocityY < 0 && nothingBelow
}

/**
 * Health dropped by more than 4 since the previous observation, or is
 * already below 6 regardless of trend. `previousHealth` is `null` on the
 * very first observation of a session; that is treated as "no drop
 * happened" rather than as a drop of unbounded size, so a fresh bot at
 * full health never fires the drop branch from a missing baseline, and the
 * comparison never throws.
 */
function isLowHpCombat(ws: WorldState, previousHealth: number | null): boolean {
  const droppedSharply = previousHealth !== null && previousHealth - ws.health > HP_DROP_THRESHOLD
  return droppedSharply || ws.health < LOW_HP_THRESHOLD
}

/**
 * Fires on distance alone. Documented deviation: pinned mineflayer exposes
 * `canSeeBlock()` for blocks only, with no reliable entity line-of-sight
 * check, and a hand-rolled raycast would invent eye-height and hitbox
 * assumptions. Erring toward fleeing a creeper behind a wall beats missing
 * one in the open. `<=` so a hostile sitting exactly at the radius counts
 * as nearby, matching this codebase's reach-boundary convention (e.g.
 * `TABLE_REACH`/`REACH` in crafting.ts/mining.ts).
 */
function isHostileNearby(ws: WorldState): boolean {
  return ws.nearbyHostiles.some((h) => h.distance <= HOSTILE_TRIGGER_RADIUS)
}

function isHungry(ws: WorldState): boolean {
  return ws.food < FOOD_THRESHOLD
}

const PREDICATES: Record<TriggerName, (ws: WorldState, previousHealth: number | null) => boolean> = {
  drowning: isDrowning,
  falling: isFalling,
  lowHpCombat: isLowHpCombat,
  hostileNearby: isHostileNearby,
  hunger: isHungry,
}

/**
 * Pure: no bot handle, no IO, no async. Returns the highest-priority
 * trigger (see `TRIGGER_PRIORITY`) whose predicate currently holds, or
 * `null` if none do. Never throws: every field `WorldState` requires has a
 * well-defined edge value (`null`, `[]`, `0`), and every predicate here
 * treats those as ordinary inputs rather than error cases.
 */
export function detect(ws: WorldState, previousHealth: number | null): TriggerName | null {
  for (const name of TRIGGER_PRIORITY) {
    if (PREDICATES[name](ws, previousHealth)) return name
  }
  return null
}
