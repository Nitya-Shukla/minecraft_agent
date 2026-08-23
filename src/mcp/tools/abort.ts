import { z } from 'zod'
import { abort } from '../../bot/movement.ts'
import type { ToolDef } from './types.ts'

/**
 * Deliberately no properties at all -- not even an optional, no-op
 * "approach" or "filter" field. A stop button that anything can refuse
 * (by mis-specifying, or by the caller believing a filter narrows what
 * gets stopped) is not a stop button. `test/mcp/tools.test.ts` asserts
 * this schema has zero keys, not merely that calling it with `{}` works.
 */
const schema = z.object({})

export const tool: ToolDef<typeof schema> = {
  name: 'abort',
  description: 'Immediately stop whatever the bot is doing -- unconditional, no arguments.',
  schema,
  handler: (ctx) => abort(ctx.bot),
}
