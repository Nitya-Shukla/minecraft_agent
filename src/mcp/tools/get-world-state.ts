import { z } from 'zod'
import { worldState } from '../../bot/perception.ts'
import type { ToolDef } from './types.ts'

const schema = z.object({})

export const tool: ToolDef<typeof schema> = {
  name: 'get_world_state',
  description: 'A full snapshot of the world as structured data: position, vitals, inventory, notable blocks and nearby entities.',
  schema,
  handler: (ctx) => Promise.resolve(worldState(ctx.bot)),
}
