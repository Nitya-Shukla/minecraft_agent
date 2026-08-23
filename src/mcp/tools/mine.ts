import { z } from 'zod'
import { mine } from '../../bot/mining.ts'
import type { ToolDef } from './types.ts'

const schema = z.object({ x: z.number(), y: z.number(), z: z.number() })

export const tool: ToolDef<typeof schema> = {
  name: 'mine',
  description: 'Approach and dig the block at a position, walking onto whatever it drops.',
  schema,
  handler: (ctx, args) => mine(ctx.bot, args),
}
