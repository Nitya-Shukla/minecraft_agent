import { z } from 'zod'
import { place } from '../../bot/consume.ts'
import type { ToolDef } from './types.ts'

const schema = z.object({ x: z.number(), y: z.number(), z: z.number(), item: z.string() })

export const tool: ToolDef<typeof schema> = {
  name: 'place',
  description: 'Place a held item so it ends up occupying the given position.',
  schema,
  handler: (ctx, args) => place(ctx.bot, args),
}
