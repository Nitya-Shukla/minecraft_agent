import { z } from 'zod'
import { eat } from '../../bot/consume.ts'
import type { ToolDef } from './types.ts'

const schema = z.object({})

export const tool: ToolDef<typeof schema> = {
  name: 'eat',
  description: 'Eat whatever food the bot is carrying.',
  schema,
  handler: (ctx) => eat(ctx.bot),
}
