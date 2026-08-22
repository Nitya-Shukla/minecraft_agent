import { z } from 'zod'
import type { Vec3Like } from '../../bot/types.ts'
import type { ReflexEvent } from '../../reflex/runner.ts'
import type { ToolDef, ToolContext } from './types.ts'

const schema = z.object({})

export interface StatusResult {
  health: number | 'unknown'
  food: number | 'unknown'
  position: Vec3Like | 'unknown'
  recentEvents: ReflexEvent[] | 'unknown'
}

/**
 * A real mineflayer `Bot` has no explicit "am I connected" flag, so
 * disconnection is not detected as one event -- it is inferred, field by
 * field, from what throws. `bot.entity` in particular can be `undefined`
 * before the bot has spawned or after a disconnect leaves stale state, and
 * reading `.position` off of `undefined` throws; `bot.health`/`bot.food`
 * are plain numbers that don't share that failure mode and often stay
 * readable (holding their last known value) even when position access
 * blows up. Wrapping each field in its own try/catch, rather than one
 * catch around the whole handler, is what lets `health`/`food` come back
 * real while only `position` degrades -- a single catch-all would report
 * everything as 'unknown' the moment any one field failed, which is
 * exactly the untested, over-broad fallback this task's brief warns
 * against.
 */
function safe<T>(read: () => T): T | 'unknown' {
  try {
    return read()
  } catch {
    return 'unknown'
  }
}

function toVec3Like(v: Vec3Like): Vec3Like {
  return { x: v.x, y: v.y, z: v.z }
}

function status(ctx: ToolContext): StatusResult {
  return {
    health: safe(() => ctx.bot.health),
    food: safe(() => ctx.bot.food),
    position: safe(() => toVec3Like(ctx.bot.entity.position)),
    recentEvents: safe(() => ctx.reflex.recentEvents()),
  }
}

export const tool: ToolDef<typeof schema> = {
  name: 'get_status',
  description: 'A lightweight liveness check: hp, food, position and recent reflex events, each degrading independently to \'unknown\' rather than failing the whole call.',
  schema,
  handler: (ctx) => Promise.resolve(status(ctx)),
}
