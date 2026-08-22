import { z } from 'zod'
import { craft } from '../../bot/crafting.ts'
import type { ToolDef } from './types.ts'

const schema = z.object({ item: z.string(), count: z.number().optional() })

export const tool: ToolDef<typeof schema> = {
  name: 'craft',
  description: 'Craft an item, reporting the measured inventory gain and, on failure, exactly why: missing ingredients, missing table, or both.',
  schema,
  handler: (ctx, args) => craft(ctx.bot, args),
}
