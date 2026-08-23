import type { Bot } from 'mineflayer'
import { Vec3 } from 'vec3'
import pathfinderPkg from 'mineflayer-pathfinder'
import type { MineResult, Vec3Like } from './types.ts'
import { collectDrop } from './pickup.ts'

const { goals } = pathfinderPkg
const { GoalLookAtBlock } = goals

/**
 * Matches the `reach` passed to `GoalLookAtBlock` below: the post-approach
 * reach check must agree with what the approach itself was aiming for.
 */
const REACH = 4

const AIR_NAMES = new Set(['air', 'cave_air', 'void_air'])

/**
 * Errors mineflayer-pathfinder's `goto()` throws when something else (the
 * reflex safety layer's `abort()`) changed the goal or stopped the path
 * out from under an in-flight approach -- see the identical note in
 * `movement.ts`. This is preemption, not a failed approach.
 */
const PREEMPTION_ERROR_NAMES = new Set(['GoalChanged', 'PathStopped'])

function isPreemption(err: unknown): boolean {
  return err instanceof Error && PREEMPTION_ERROR_NAMES.has(err.name)
}

function toVec3Like(v: Vec3Like): Vec3Like {
  return { x: v.x, y: v.y, z: v.z }
}

function distance(a: Vec3Like, b: Vec3Like): number {
  return Math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)
}

function isAir(name: string): boolean {
  return AIR_NAMES.has(name)
}

/**
 * Approaches the block the way `mineflayer-collectblock` does: a
 * `GoalLookAtBlock` resolves instantly from a stance that's already fine
 * and repositions from a bad one. `goto()` resolving proves nothing about
 * whether the approach actually worked -- see `moveTo` in `movement.ts` --
 * so reach is re-checked independently by the caller once this returns.
 */
async function approach(bot: Bot, pos: Vec3): Promise<{ aborted: boolean }> {
  // mineflayer-pathfinder depends on its own nested copy of `vec3`
  // (0.2.x) while this package (and mineflayer itself) depend on 0.1.x --
  // two structurally-identical but nominally distinct `Vec3` classes.
  // `GoalLookAtBlock` only ever reads x/y/z and calls `.offset()`, which
  // both versions implement identically; this cast just satisfies the
  // duplicate-package type mismatch, not a real behavioral difference.
  const goalPos = pos as unknown as ConstructorParameters<typeof GoalLookAtBlock>[0]
  const goal = new GoalLookAtBlock(goalPos, bot.world, { reach: REACH })
  try {
    await bot.pathfinder.goto(goal)
  } catch (err) {
    if (isPreemption(err)) return { aborted: true }
    throw err
  }
  return { aborted: false }
}

/**
 * Mines the block at `p`.
 *
 * Sequence (see task-7-brief.md for the full rationale): approach with a
 * `GoalLookAtBlock`; refuse rather than swing blind if still out of reach
 * afterwards; dig, treating a reflex abort (`Error('Digging aborted')`
 * from `bot.stopDigging()`) as preemption rather than failure; re-read the
 * block, since `bot.dig()` resolving does not by itself prove the server
 * accepted the break; and finally walk onto whatever dropped so
 * `pickedUp` reflects a measured inventory gain rather than an
 * assumption. Mining a block and *having* it are the same operation to
 * any caller -- see `pickup.ts` for why that last step is not optional
 * polish.
 */
export async function mine(bot: Bot, p: Vec3Like): Promise<MineResult> {
  const target = new Vec3(p.x, p.y, p.z)
  const block = bot.blockAt(target)
  const blockName = block?.name ?? 'air'
  if (!block || isAir(blockName)) {
    return { mined: false, block: 'air', aborted: false }
  }

  const approached = await approach(bot, target)
  if (approached.aborted) {
    return { mined: false, block: blockName, aborted: true }
  }

  if (distance(toVec3Like(bot.entity.position), p) > REACH) {
    return { mined: false, block: blockName, aborted: false, reason: 'out_of_reach' }
  }

  try {
    await bot.dig(block)
  } catch (err) {
    if (err instanceof Error && err.message === 'Digging aborted') {
      return { mined: false, block: blockName, aborted: true }
    }
    throw err
  }

  // bot.dig() resolving does not prove the server accepted the break --
  // the same caution movement.ts gives goto(). A block that still reads
  // as the same block it was before is not a confirmed break.
  const after = bot.blockAt(target)
  if (after && after.name === blockName) {
    return { mined: false, block: blockName, aborted: false, reason: 'dig_not_confirmed' }
  }

  const pickedUp = await collectDrop(bot, p)
  return { mined: true, block: blockName, aborted: false, pickedUp }
}
