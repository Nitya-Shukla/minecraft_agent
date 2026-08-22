import { z } from 'zod'
import { moveTo } from '../../bot/movement.ts'
import type { ToolDef } from './types.ts'

const schema = z.object({ x: z.number(), y: z.number(), z: z.number() })

export const tool: ToolDef<typeof schema> = {
  name: 'move_to',
  description: 'Walk the bot to a position, reporting whether it actually arrived rather than trusting the pathfinder to resolve.',
  schema,
  handler: (ctx, args) => moveTo(ctx.bot, args),
}
