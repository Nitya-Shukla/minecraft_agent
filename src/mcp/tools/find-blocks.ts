import { z } from 'zod'
import { findBlocks } from '../../bot/perception.ts'
import type { ToolDef } from './types.ts'

const schema = z.object({
  names: z.union([z.string(), z.array(z.string())]),
  radius: z.number().optional(),
  count: z.number().optional(),
})

export const tool: ToolDef<typeof schema> = {
  name: 'find_blocks',
  description: 'Find the nearest blocks matching one or more names, reporting any name that did not resolve.',
  schema,
  handler: (ctx, args) => Promise.resolve(findBlocks(ctx.bot, args)),
}
