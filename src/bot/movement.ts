import type { Bot } from 'mineflayer'
import pathfinderPkg from 'mineflayer-pathfinder'
import type { MoveResult, Vec3Like } from './types.ts'

const { goals } = pathfinderPkg
const { GoalNear } = goals

/**
 * `GoalNear`'s own success radius is 1 block. `goto()` resolving proves
 * nothing about whether the bot moved (see the comment on `moveTo` below),
 * so arrival is re-checked independently against the bot's real position.
 * A little slack over the goal's own radius absorbs the gap between "the
 * goal's isEnd() fired" and "the position we read a tick later."
 */
const ARRIVAL_TOLERANCE = 2
const GOAL_RANGE = 1

/**
 * Errors mineflayer-pathfinder's `goto()` throws (by `.name`, see
 * lib/goto.js) when something *else* changed the pathfinder's goal or
 * stopped its path out from under an in-flight `goto()` call. Both are the
 * reflex safety layer (or another caller) seizing control mid-move, not a
 * failure of this move -- they must resolve, not reject.
 */
const PREEMPTION_ERROR_NAMES = new Set(['GoalChanged', 'PathStopped'])

function toVec3Like(v: Vec3Like): Vec3Like {
  return { x: v.x, y: v.y, z: v.z }
}

function distance(a: Vec3Like, b: Vec3Like): number {
  return Math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)
}

function isPreemption(err: unknown): boolean {
  return err instanceof Error && PREEMPTION_ERROR_NAMES.has(err.name)
}

/**
 * `await bot.pathfinder.goto(goal)` resolving proves nothing about whether
 * the bot moved. Pathfinder's best-node tracking never improves past the
 * start node when no path exists, and its `noPathListener` short-circuits
 * on an empty path *before* the `noPath` status is ever checked -- so
 * `goto()` resolves cleanly while the bot never left its start block. In
 * the previous system this hid a bot standing on a tree canopy for hours:
 * every move "succeeded" and the wrong things got blamed for the
 * consequences. Reporting `arrived: true` on resolution alone is a lie;
 * actual proximity to the target is what gets checked here.
 *
 * A `GoalChanged`/`PathStopped` rejection means an external caller (the
 * reflex safety layer) preempted this move -- that resolves normally with
 * `aborted: true` rather than throwing. Any other rejection (`NoPath`,
 * `Timeout`, ...) is a genuine pathfinding failure and propagates.
 */
export async function moveTo(bot: Bot, p: Vec3Like): Promise<MoveResult> {
  const goal = new GoalNear(p.x, p.y, p.z, GOAL_RANGE)
  try {
    await bot.pathfinder.goto(goal)
  } catch (err) {
    if (isPreemption(err)) {
      return { arrived: false, position: toVec3Like(bot.entity.position), aborted: true }
    }
    throw err
  }
  const position = toVec3Like(bot.entity.position)
  return { arrived: distance(position, p) <= ARRIVAL_TOLERANCE, position, aborted: false }
}

/**
 * Safe to call whether or not a move is in progress: `setGoal(null)` on an
 * idle pathfinder is a no-op and `stopDigging()` returns early when there
 * is no dig target. `wasActive` is reported from state read *before*
 * either call, so a caller (the reflex safety layer) can tell whether this
 * abort actually interrupted something.
 */
export async function abort(bot: Bot): Promise<{ aborted: true; wasActive: boolean }> {
  const wasActive = bot.pathfinder.goal !== null
  bot.pathfinder.setGoal(null)
  bot.stopDigging()
  return { aborted: true, wasActive }
}
