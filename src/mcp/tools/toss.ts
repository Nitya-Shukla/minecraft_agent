import { z } from 'zod'
import { toss } from '../../bot/toss.ts'
import type { ToolDef } from './types.ts'

const schema = z.object({ item: z.string(), count: z.number().optional() })

export const tool: ToolDef<typeof schema> = {
  name: 'toss',
  description: 'Drop an item from inventory into the world -- the only way to give an item to a nearby player. Reports the measured count actually dropped.',
  schema,
  handler: (ctx, args) => toss(ctx.bot, args),
}
